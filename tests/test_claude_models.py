import pytest

from backend.agents import llm_factory as lf
from backend.settings import settings


@pytest.fixture
def paid(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", None)
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", "sk-ant-fake0001claude")
    lf.get_claude_chat_model.cache_clear()
    yield
    lf.get_claude_chat_model.cache_clear()


def _sent_temperature(client):
    payload = client._get_request_payload([("human", "x")])
    return payload.get("temperature", payload.get("extra_body", {}).get("temperature"))


def test_defaults_avoid_retired_models():
    fields = type(settings).model_fields
    assert fields["CLAUDE_MAIN_MODEL"].default == "claude-sonnet-4-6"
    assert fields["OPENAI_MODEL"].default == "gpt-5.2"


@pytest.mark.parametrize("base_url", [None, "https://openrouter.ai/api/v1"])
@pytest.mark.parametrize("model, sent", [("claude-sonnet-4-6", 0.5), ("claude-opus-4-6", 0.5), ("claude-sonnet-4.6", 0.5),
                                         ("claude-sonnet-5-5", None), ("claude-opus-5-5", None),
                                         ("claude-sonnet-6", None)])
def test_temperature_goes_only_to_models_that_accept_it(paid, monkeypatch, base_url, model, sent):
    monkeypatch.setattr(settings, "CLAUDE_BASE_URL", base_url)
    assert _sent_temperature(lf.get_claude_chat_model(model=model, temperature=0.5)) == sent


def test_dropping_temperature_is_logged(paid, monkeypatch, caplog):
    monkeypatch.setattr(settings, "CLAUDE_BASE_URL", None)
    lf.get_claude_chat_model(model="claude-opus-5-5", temperature=0.5)
    assert "MODEL_DEFAULT_SAMPLING model=claude-opus-5-5 ignores temperature=0.5" in caplog.text
