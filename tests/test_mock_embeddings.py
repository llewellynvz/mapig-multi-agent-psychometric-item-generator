"""Regression tests for deterministic mock-mode embeddings (zero-key mock).

These cover the feature-hashed fallback used when APP_MODE=mock so the full
UI renders (PFA / correlation / comparison) without any API credentials.
"""

import numpy as np

from backend.agents.correlation_estimator import _mock_embed_texts


def test_mock_embeddings_are_deterministic():
    texts = ["I feel accepted at work", "I feel included at work"]
    assert np.allclose(_mock_embed_texts(texts), _mock_embed_texts(texts))


def test_mock_embeddings_are_unit_norm():
    texts = ["I feel accepted at work", "People value my contributions"]
    norms = np.linalg.norm(_mock_embed_texts(texts), axis=1)
    assert np.allclose(norms, 1.0)


def test_mock_embeddings_preserve_lexical_similarity():
    similar_a = "I feel accepted by the people I work with"
    similar_b = "I feel accepted by my coworkers at work"
    different = "quantum physics equations solve complex problems"
    vecs = _mock_embed_texts([similar_a, similar_b, different])
    sim_ab = float(vecs[0] @ vecs[1])
    sim_ac = float(vecs[0] @ vecs[2])
    assert sim_ab > sim_ac
