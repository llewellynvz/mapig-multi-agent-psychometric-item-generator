"""Unit tests for the schema-level fixes (is_unidimensional default, issue cap)."""

import json

import httpx
import pytest
from langchain_openai import ChatOpenAI

from backend.schemas import (
    BiasReviewResponse,
    ContentReviewResponse,
    LinguisticReviewResponse,
    ReviewComment,
    UserRequest,
)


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
    ("no major issue, minor wording", 3), ("critical, not minor", 3), ("High", 4),
    ("not particularly severe", 3), ("not overly critical", 3), ("not at all critical", 3), ("wasn't severe", 3),
    ("isn\u2019t critical", 3), ("hardly critical", 3), ("less severe", 3), ("significant and urgent", 4),
    ("severely misleading", 5), ("highly problematic", 4), ("high_severity", 4), ("severity_high", 4), ("not_severe", 3),
])
def test_severity_reads_word_starts_and_negation(text, expected):
    assert ReviewComment(type="content", issue="xxx", severity=text).severity == expected


@pytest.mark.parametrize("schema", [LinguisticReviewResponse, BiasReviewResponse, ContentReviewResponse])
def test_strict_reviewer_request_has_no_default_and_an_omitted_severity_is_3(schema):
    sent = []
    content = json.dumps({"comments": [{"type": "bias", "issue": "xxx"}]})
    reply = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
             "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}
    transport = httpx.MockTransport(lambda request: sent.append(json.loads(request.content)) or httpx.Response(200, json=reply))
    llm = ChatOpenAI(model="gpt-5.4-mini", api_key="test", http_client=httpx.Client(transport=transport))

    parsed = llm.with_structured_output(schema, strict=True).invoke("hi")

    sent_schema = sent[0]["response_format"]["json_schema"]
    assert sent_schema["strict"] is True and '"default"' not in json.dumps(sent_schema)
    assert "severity" in sent_schema["schema"]["$defs"]["ReviewComment"]["required"]
    assert parsed.comments[0].severity == 3


def test_severity_clamps_out_of_range():
    """Out-of-range ints clamp to [1,5] instead of failing."""
    assert ReviewComment(type="content", issue="xxx", severity=7).severity == 5
    assert ReviewComment(type="content", issue="xxx", severity=-2).severity == 1
