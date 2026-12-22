"""Unit tests for the schema-level fixes (is_unidimensional default, issue cap)."""

import pytest

from backend.schemas import ReviewComment, UserRequest


def test_is_unidimensional_defaults_false():
    """Regression: the True default silently collapsed multi-facet constructs."""
    req = UserRequest(
        construct_name="Grit",
        construct_definition="Perseverance and passion for long-term goals",
        target_population="adults",
        response_scale="5-point Likert",
    )
    assert req.is_unidimensional is False


def test_issue_field_accepts_long_text():
    """Regression: the 210-char cap crashed the content reviewer (string_too_long)."""
    c = ReviewComment(type="content", issue="x" * 400, severity=3)
    assert len(c.issue) == 400


def test_severity_coerces_float():
    """Regression: a float severity (3.5) crashed LinguisticReviewResponse validation."""
    c = ReviewComment(type="linguistic", issue="ambiguous wording", severity=3.5)
    assert c.severity == 4


def test_severity_coerces_word():
    """Regression: word severities map to their 1-5 value."""
    assert ReviewComment(type="bias", issue="xxx", severity="blocking").severity == 5
    assert ReviewComment(type="bias", issue="xxx", severity="nitpick").severity == 1
    assert ReviewComment(type="bias", issue="xxx", severity="needs revision").severity == 3


def test_severity_missing_defaults_to_3():
    """Regression: omitted severity defaults to 'needs revision'."""
    assert ReviewComment(type="content", issue="xxx").severity == 3
    assert ReviewComment(type="content", issue="xxx", severity=None).severity == 3


@pytest.mark.parametrize("text, expected", [
    ("insignificant", 3), ("non-critical", 3), ("not severe", 3), ("not a critical issue", 3), ("not very severe", 3),
    ("no major issue, minor wording", 2), ("critical, not minor", 5), ("High", 4),
])
def test_severity_reads_whole_words_and_negation(text, expected):
    assert ReviewComment(type="content", issue="xxx", severity=text).severity == expected


def test_severity_clamps_out_of_range():
    """Out-of-range ints clamp to [1,5] instead of failing."""
    assert ReviewComment(type="content", issue="xxx", severity=7).severity == 5
    assert ReviewComment(type="content", issue="xxx", severity=-2).severity == 1
