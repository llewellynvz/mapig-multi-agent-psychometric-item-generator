"""Tests for the derivative guard (detection only — no LLM calls)."""
import json
import unicodedata

import pytest
from cryptography.fernet import Fernet

from backend.agents.derivative_guard import (
    DEFAULT_LIBRARY_PATH,
    encrypted_path,
    find_derivative_items,
    load_published_library,
)
from backend.schemas import DraftItem
from backend.settings import settings
from scripts import encrypt_item_library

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


def test_library_loads(library):
    assert len(library) == 5
    assert ("the kettle in my kitchen boils very quickly", "Invented scale A") in library
    assert ("on rainy days i am reading by the window", "Invented scale B") in library


def test_missing_library_warns_and_checks_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(settings, "PUBLISHED_LIBRARY_KEY", None)
    assert load_published_library(tmp_path / "absent.json") == []
    assert "DERIVATIVE_GUARD library not found" in caplog.text
    assert find_derivative_items([_mk("My garden feeds me")], [], threshold=0.80) == []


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


@pytest.fixture()
def shipping(tmp_path, monkeypatch):
    path = tmp_path / "library.json"
    path.write_text(json.dumps(INVENTED_LIBRARY), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(encrypt_item_library, "DEFAULT_LIBRARY_PATH", path)
    monkeypatch.setattr(settings, "PUBLISHED_LIBRARY_KEY", None)
    return path


def test_encrypting_uses_the_key_the_app_uses(shipping, monkeypatch):
    monkeypatch.setattr(settings, "PUBLISHED_LIBRARY_KEY", KEY)

    encrypt_item_library.main()

    assert Fernet(KEY).decrypt(encrypted_path(shipping).read_bytes()) == shipping.read_bytes()
    assert not (shipping.parent / ".env").exists()


def test_encrypting_never_replaces_a_lost_key(shipping):
    encrypted_path(shipping).write_bytes(b"opened by a key that is not here")

    with pytest.raises(SystemExit, match="empty PUBLISHED_LIBRARY_KEY system variable hides"):
        encrypt_item_library.main()

    assert encrypted_path(shipping).read_bytes() == b"opened by a key that is not here"
    assert not (shipping.parent / ".env").exists()


def test_first_encryption_saves_a_new_key(shipping):
    encrypt_item_library.main()

    key = (shipping.parent / ".env").read_text(encoding="utf-8").split("=", 1)[1].strip()
    assert Fernet(key).decrypt(encrypted_path(shipping).read_bytes()) == shipping.read_bytes()


@pytest.mark.parametrize("published, copy, other", [
    ("我的花园在雨天养活我", "我的花园在雨天养活我。", "我每天早上给水壶加水"),
    ("Mój ogród żywi mnie w deszczowe dni", unicodedata.normalize("NFD", "Mój ogród żywi mnie w deszczowe dni!"), "Codziennie rano napełniam czajnik"),
    ("I'm glad I don't own a kettle", "I’m glad I don’t own a kettle.", "I'm sure I'd like it if we'd talk"),
])
def test_copies_are_found_in_any_script_and_with_curly_apostrophes(tmp_path, published, copy, other):
    path = tmp_path / "library.json"
    path.write_text(json.dumps({"Invented scale": [published]}), encoding="utf-8")

    flagged = find_derivative_items([_mk(copy), _mk(other)], load_published_library(path), threshold=0.80)

    assert [(i, ratio) for i, _match, _instrument, ratio in flagged] == [(0, 1.0)]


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
