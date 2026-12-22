"""Unit tests for the near-duplicate item removal fix."""

import numpy as np

from backend import graph
from backend.agents import deduplicator
from backend.analytics import similarity_calculator
from backend.schemas import DraftItem


def _item(text):
    return DraftItem(item_text=text, construct_name="Test", rationale="reasonable")


def test_single_item_noop():
    kept, dropped = deduplicator.deduplicate_items([_item("only item")])
    assert len(kept) == 1
    assert dropped == []


def test_exact_duplicate_fallback(monkeypatch):
    """When embedding is unavailable, fall back to exact-string dedup."""
    import backend.agents.correlation_estimator as ce

    def _boom(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(ce, "embed_items_sync", _boom)
    items = [
        _item("I feel energised at work"),
        _item("I feel energised at work"),
        _item("a different item"),
    ]
    kept, dropped = deduplicator.deduplicate_items(items)
    assert dropped == [1]
    assert len(kept) == 2


def test_near_duplicate_cosine_dedup(monkeypatch):
    """Items 0 and 1 are near-identical; item 1 must be dropped at threshold 0.85."""
    import backend.agents.correlation_estimator as ce

    monkeypatch.setattr(deduplicator.settings, "APP_MODE", "claude")
    vecs = {
        "I feel energised when I work": [1.0, 0.0],
        "I feel energised while I work": [0.99, 0.01],
        "a totally different item": [0.0, 1.0],
    }

    def fake_embed(texts, model=None):
        return np.array([vecs[t] for t in texts])

    def fake_cosine(emb):
        emb = np.asarray(emb, dtype=float)
        emb = emb / (np.linalg.norm(emb, axis=1, keepdims=True) + 1e-12)
        return emb @ emb.T

    monkeypatch.setattr(ce, "embed_items_sync", fake_embed)
    monkeypatch.setattr(ce, "compute_cosine_similarity_matrix", fake_cosine)

    items = [
        _item("I feel energised when I work"),
        _item("I feel energised while I work"),
        _item("a totally different item"),
    ]
    kept, dropped = deduplicator.deduplicate_items(items, threshold=0.85)
    assert dropped == [1]
    assert len(kept) == 2


def test_plagiarism_check_uses_the_shared_embedding_call(monkeypatch):
    calls = []

    def fake_embed(texts, model=None):
        calls.append((texts, model))
        return np.array([[1.0, 0.0], [0.0, 1.0], [1.0, 0.0]])

    monkeypatch.setattr(similarity_calculator.settings, "APP_MODE", "claude")
    monkeypatch.setattr(similarity_calculator, "embed_items_sync", fake_embed)

    flagged = similarity_calculator.PlagiarismDetector(0.75).detect_plagiarism(["one", "two"], ["published"], "Invented scale")

    assert list(flagged) == [0] and calls == [(["one", "two", "published"], "text-embedding-3-small")]


def test_diversity_check_warns_about_near_identical_items(monkeypatch, caplog):
    monkeypatch.setattr(graph, "embed_items_sync", lambda texts: np.ones((len(texts), 2)))

    graph._check_item_diversity([_item(f"item number {i}") for i in range(3)])

    assert "ITEM_HOMOGENEITY_WARNING" in caplog.text


def test_mock_mode_drops_only_exact_repeats(monkeypatch):
    monkeypatch.setattr(deduplicator.settings, "APP_MODE", "mock")
    items = [_item(f"I feel a sense of belonging at my workplace. (Item {i})") for i in (1, 2, 2, 3)]

    assert deduplicator.deduplicate_items(items)[1] == [2]


def test_distinct_items_kept(monkeypatch):
    import backend.agents.correlation_estimator as ce

    monkeypatch.setattr(deduplicator.settings, "APP_MODE", "claude")
    vecs = {
        "first item": [1.0, 0.0],
        "second item": [0.0, 1.0],
    }

    def fake_embed(texts, model=None):
        return np.array([vecs[t] for t in texts])

    def fake_cosine(emb):
        emb = np.asarray(emb, dtype=float)
        emb = emb / (np.linalg.norm(emb, axis=1, keepdims=True) + 1e-12)
        return emb @ emb.T

    monkeypatch.setattr(ce, "embed_items_sync", fake_embed)
    monkeypatch.setattr(ce, "compute_cosine_similarity_matrix", fake_cosine)

    items = [_item("first item"), _item("second item")]
    kept, dropped = deduplicator.deduplicate_items(items, threshold=0.85)
    assert dropped == []
    assert len(kept) == 2
