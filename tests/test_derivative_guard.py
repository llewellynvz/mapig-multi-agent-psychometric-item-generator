"""Tests for the derivative guard (detection only — no LLM calls)."""
from backend.agents.derivative_guard import (
    find_derivative_items,
    load_published_library,
    normalize_text,
)
from backend.schemas import DraftItem


def _mk(text: str) -> DraftItem:
    return DraftItem(
        item_text=text,
        construct_name="Test",
        rationale="Test rationale for this item.",
    )


def test_normalize_text():
    assert normalize_text("The conditions of my life are excellent.") == (
        "the conditions of my life are excellent"
    )
    assert normalize_text("  My   Work  Inspires Me! ") == "my work inspires me"


def test_library_loads():
    lib = load_published_library()
    assert len(lib) >= 50  # 53 benchmark items
    texts = {t for (t, _) in lib}
    assert "the conditions of my life are excellent" in texts
    assert "at my work i feel bursting with energy" in texts


def test_detects_verbatim_and_near():
    lib = load_published_library()
    items = [
        _mk("The conditions of my life are excellent."),           # verbatim SWLS
        _mk("I have gotten the important things I want in life."),  # near SWLS
        _mk("My work inspires me"),                                 # near UWES
        _mk("I'm proud of the work I do"),                          # near UWES
        _mk("I stay focused on my main goals over long periods."),  # clean grit
    ]
    flagged = find_derivative_items(items, lib, threshold=0.80)
    flagged_indices = {i for (i, *_rest) in flagged}
    assert flagged_indices == {0, 1, 2, 3}
    assert 4 not in flagged_indices


def test_clean_items_not_flagged():
    lib = load_published_library()
    items = [
        _mk("I stay focused on my main goals over long periods."),
        _mk("I keep working hard even when progress is slow."),
        _mk("I feel worn out"),
        _mk("Dealing with clients exhausts me"),
    ]
    flagged = find_derivative_items(items, lib, threshold=0.80)
    assert flagged == []
