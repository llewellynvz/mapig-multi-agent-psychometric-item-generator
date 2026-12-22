"""Tests for the derivative guard (detection only — no LLM calls)."""
import json

import pytest
from cryptography.fernet import Fernet

from backend.agents.derivative_guard import (
    DEFAULT_LIBRARY_PATH,
    encrypted_path,
    find_derivative_items,
    load_published_library,
    normalize_text,
)
from backend.schemas import DraftItem
from backend.settings import settings

KEY, OTHER_KEY = Fernet.generate_key().decode(), Fernet.generate_key().decode()
INVENTED_LIBRARY = {
    "Invented scale A": [
        "The kettle in my kitchen boils very quickly.",
        "So far I have found the best umbrellas in town.",
    ],
    "Invented scale B": [
        "My garden feeds me",
        "I am fond of the soup that I cook",
        "On rainy days, I am reading by the window",
    ],
}


@pytest.fixture()
def library(tmp_path):
    path = tmp_path / "library.json"
    path.write_text(json.dumps(INVENTED_LIBRARY), encoding="utf-8")
    return load_published_library(path)


def _mk(text: str) -> DraftItem:
    return DraftItem(
        item_text=text,
        construct_name="Test",
        rationale="Test rationale for this item.",
    )


def test_normalize_text():
    assert normalize_text("The kettle in my kitchen boils very quickly.") == (
        "the kettle in my kitchen boils very quickly"
    )
    assert normalize_text("  My   Garden  Feeds Me! ") == "my garden feeds me"


def test_library_loads(library):
    assert len(library) == 5
    assert ("the kettle in my kitchen boils very quickly", "Invented scale A") in library
    assert ("on rainy days i am reading by the window", "Invented scale B") in library


def test_missing_library_warns_and_checks_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(settings, "PUBLISHED_LIBRARY_KEY", None)
    assert load_published_library(tmp_path / "absent.json") == []
    assert "DERIVATIVE_GUARD library not found" in caplog.text
    assert find_derivative_items([_mk("My garden feeds me")], []) == []


@pytest.mark.parametrize("key, loaded", [
    pytest.param(KEY, 5, id="right key"),
    pytest.param(OTHER_KEY, 0, id="wrong key"),
    pytest.param("not a key", 0, id="malformed key"),
    pytest.param(None, 0, id="no key"),
])
def test_encrypted_library_opens_only_with_its_key(tmp_path, monkeypatch, caplog, key, loaded):
    path = tmp_path / "library.json"
    encrypted_path(path).write_bytes(Fernet(KEY).encrypt(json.dumps(INVENTED_LIBRARY).encode()))
    monkeypatch.setattr(settings, "PUBLISHED_LIBRARY_KEY", key)

    assert len(load_published_library(path)) == loaded
    assert [r.levelname for r in caplog.records] == ([] if loaded else ["WARNING"])
    assert not key or key not in caplog.text


def test_shipped_library_is_where_the_guard_looks():
    assert encrypted_path(DEFAULT_LIBRARY_PATH).exists()


def test_detects_verbatim_and_near(library):
    items = [
        _mk("The kettle in my kitchen boils very quickly."),
        _mk("I have found the best umbrellas in town."),
        _mk("My garden feeds us"),
        _mk("I'm fond of the soup I cook"),
        _mk("I stay focused on my main goals over long periods."),
    ]
    flagged = find_derivative_items(items, library, threshold=0.80)
    assert {i for (i, *_rest) in flagged} == {0, 1, 2, 3}


def test_clean_items_not_flagged(library):
    items = [
        _mk("I stay focused on my main goals over long periods."),
        _mk("I keep working hard even when progress is slow."),
        _mk("I feel worn out"),
        _mk("Dealing with clients exhausts me"),
    ]
    assert find_derivative_items(items, library, threshold=0.80) == []
