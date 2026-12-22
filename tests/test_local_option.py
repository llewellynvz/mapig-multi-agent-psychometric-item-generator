import io
import json
import types
import urllib.error

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_openai import ChatOpenAI

from backend import graph, main
from backend.agents import correlation_estimator as ce
from backend.agents import instrument_searcher, llm_factory as lf, openalex_search, persona_validator, web_surfer
from backend.agents.llm_utils import TokenUsage
from backend.schemas import DraftItem, PersonaValidationResponse, UserRequest
from backend.settings import settings

LOCAL = "http://localhost:11434/v1"


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", LOCAL)
    monkeypatch.setattr(settings, "APP_MODE", "claude")
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", "local")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "local")
    lf.get_claude_chat_model.cache_clear()
    lf.get_openai_chat_model.cache_clear()
    yield
    lf.get_claude_chat_model.cache_clear()
    lf.get_openai_chat_model.cache_clear()


def _request():
    return UserRequest(construct_name="Burnout", construct_definition="Prolonged exhaustion with three facets.",
                       target_population="Workers", response_scale="5-point frequency", item_count=9)


def test_local_option_routes_every_client_and_embedding_to_the_local_endpoint(local_mode):
    clients = [
        lf.get_chat_model_for_agent("item_writer", "claude", False),
        lf.get_chat_model_for_agent("critic", "claude", True),
        lf.get_claude_chat_model(model=settings.VALIDATOR_MODEL, temperature=0.5),
        lf.get_validator_model(),
        lf.get_openai_chat_model(),
        lf.get_gpt52_analytics_model(),
        lf.get_chat_model(),
    ]
    assert {(c.openai_api_base, c.model_name) for c in clients} == {(LOCAL, settings.LOCAL_LLM_MODEL)}
    assert {c.reasoning_effort for c in clients} == {None}
    for requested in (None, "text-embedding-3-small"):
        kwargs, model, is_azure = ce._embedding_target(requested)
        assert (kwargs["base_url"], model, is_azure) == (LOCAL, settings.LOCAL_EMBEDDING_MODEL, False)
    assert ce.active_embedding_model() == settings.LOCAL_EMBEDDING_MODEL


def test_mock_embeddings_are_not_labelled_with_a_real_model(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", None)
    monkeypatch.setattr(settings, "APP_MODE", "mock")
    assert ce.active_embedding_model("text-embedding-3-large") == "mock"


def test_audit_names_the_model_that_validated_and_forgets_the_last_run(local_mode, monkeypatch):
    item = DraftItem(item_text="I feel worn out after work.", construct_name="Burnout", rationale="Targets exhaustion.")
    scored = {"item_index": 0, "item_text": item.item_text, "weighted_score": 8.0, "accept": True, "attempt": 1, "dimension_scores": [
        {"dimension": d, "reasoning": "", "score": 8} for d in ("correspondence", "distinctiveness", "clarity", "specificity")]}
    reply = {"id": "x", "object": "chat.completion", "created": 0, "model": "m", "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
             "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({"validations": [scored]})}}]}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=reply))
    local = ChatOpenAI(model="gemma-local", api_key="local", base_url=LOCAL, http_client=httpx.Client(transport=transport))
    monkeypatch.setattr(lf, "_local_chat_model", lambda *args: local)
    monkeypatch.setattr(graph, "check_construct_definition_coherence", lambda request: None)
    monkeypatch.setattr(settings, "PERSONA_VALIDATOR_ENABLED", True)
    helper = TokenUsage(model_name="gemma-helper", input_tokens=10, output_tokens=5, total_tokens=15)
    monkeypatch.setattr(persona_validator, "validate_with_personas", lambda request, items: (PersonaValidationResponse(), helper))
    for name in ("DERIVATIVE_GUARD_ENABLED", "PFA_ENABLED"):
        monkeypatch.setattr(settings, name, False)
    state = {"user_request": _request(), "draft_items": [item], "tokens_by_model": {"last-run": 9}, "validation_models": ["last-run"]}

    for node in (graph.init_run, lambda s: graph.validation_node(s).update):
        state = {**state, **node(state)}
    audit = graph.finalize_node(state)["final_output"].audit

    assert audit.validation_model_used == "gemma-local"
    assert audit.model_info["tokens_by_model"] == {"gemma-local": 120, "gemma-helper": 15}
    retried = graph.finalize_node({**state, "validation_models": ["model-a", "", "model-b"]})["final_output"].audit
    assert retried.validation_model_used == "model-a, model-b"


def test_local_option_can_switch_off_thinking(local_mode, monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_REASONING_EFFORT", "none")
    lf.get_claude_chat_model.cache_clear()
    assert lf.get_claude_chat_model(model=settings.VALIDATOR_MODEL)._get_request_payload([("human", "x")])["reasoning_effort"] == "none"


def test_local_calls_keep_the_long_local_timeout(local_mode):
    model = lf.get_chat_model_for_agent("meta_editor", "claude", timeout=15, max_retries=0)
    assert model.request_timeout == settings.LOCAL_LLM_TIMEOUT
    assert ce._embed_timeout() == settings.LOCAL_LLM_TIMEOUT


def test_local_option_refuses_perplexity(local_mode, monkeypatch):
    monkeypatch.setattr(settings, "PERPLEXITY_API_KEY", "set")
    with pytest.raises(RuntimeError, match="LOCAL_LLM_BASE_URL"):
        web_surfer.surf(_request())
    instrument = object()
    assert instrument_searcher._fetch_instrument_items(instrument) is instrument


def test_openalex_keeps_only_listed_sources_and_unique_ids(local_mode, monkeypatch):
    works = [{"url": f"https://doi.org/10.1/{i}", "title": f"Paper {i}", "year": 2020, "snippet": f"Abstract {i}."}
             for i in range(3)]
    monkeypatch.setattr(openalex_search, "_search", lambda query: works)
    reply = ('{"evidence": ['
             '{"source_id": "a", "title": "t", "quote": "Abstract 0.", "url_or_docref": "https://doi.org/10.1/0"},'
             '{"source_id": "a", "title": "t", "quote": "Abstract 1.", "url_or_docref": "https://doi.org/10.1/1"},'
             '{"source_id": "b", "title": "t", "quote": "Abstract 0.", "url_or_docref": "https://made.up/paper"}]}')
    monkeypatch.setattr(openalex_search, "get_chat_model",
                        lambda: type("M", (), {"invoke": lambda self, m: type("R", (), {"content": reply})()})())
    evidence = openalex_search.surf_openalex(_request()).evidence
    urls = [e.url_or_docref for e in evidence]
    assert (evidence[0].source_id, evidence[0].quote) == ("a", "Abstract 0.")
    assert "b" not in {e.source_id for e in evidence}
    assert "https://made.up/paper" not in urls
    assert len({e.source_id for e in evidence}) == len(evidence)
    assert set(urls) <= {w["url"] for w in works}


def test_openalex_rejects_an_empty_quote(local_mode, monkeypatch):
    works = [{"url": "https://doi.org/10.1/0", "title": "Paper 0", "year": 2020, "snippet": "Abstract 0."}]
    monkeypatch.setattr(openalex_search, "_search", lambda query: works)
    reply = '{"evidence": [{"source_id": "a", "title": "t", "quote": "  ", "url_or_docref": "https://doi.org/10.1/0"}]}'
    monkeypatch.setattr(openalex_search, "get_chat_model",
                        lambda: type("M", (), {"invoke": lambda self, m: type("R", (), {"content": reply})()})())
    evidence = openalex_search.surf_openalex(_request()).evidence
    assert [e.quote for e in evidence] == ["Abstract 0."]


def test_openalex_treats_a_web_page_reply_as_a_failed_search(local_mode, monkeypatch, caplog):
    page = httpx.Response(200, text="<html>Sign in to the network</html>")
    monkeypatch.setattr(openalex_search.httpx.Client, "get", lambda self, url, **kwargs: page)

    assert openalex_search.surf_openalex(_request()).evidence == []
    assert "OPENALEX_SEARCH failed" in caplog.text


def test_openalex_calls_no_model_in_mock_mode(monkeypatch):
    works = [{"url": "https://doi.org/10.1/a", "title": "A", "year": 2020, "snippet": "An abstract about the construct."}]
    monkeypatch.setattr(openalex_search.settings, "APP_MODE", "mock")
    monkeypatch.setattr(openalex_search, "_search", lambda query: works)
    monkeypatch.setattr(openalex_search, "get_chat_model", lambda: pytest.fail("a model was called"))

    assert [e.url_or_docref for e in openalex_search.surf_openalex(_request()).evidence] == ["https://doi.org/10.1/a"]


def test_openalex_keeps_the_abstracts_when_the_model_call_fails(local_mode, monkeypatch):
    works = [{"url": f"https://doi.org/10.1/{i}", "title": f"Paper {i}", "year": 2020, "snippet": f"Abstract {i}."}
             for i in range(2)]
    monkeypatch.setattr(openalex_search, "_search", lambda query: works)

    def fail(self, m):
        raise TimeoutError

    monkeypatch.setattr(openalex_search, "get_chat_model", lambda: type("M", (), {"invoke": fail})())
    evidence = openalex_search.surf_openalex(_request()).evidence
    assert [e.quote for e in evidence] == ["Abstract 0.", "Abstract 1."]


def test_local_option_is_off_by_default(monkeypatch):
    _clean_env(monkeypatch)
    s = type(settings)(_env_file=None)
    assert (s.LOCAL_LLM_BASE_URL, s.PIPELINE_TIME_BUDGET_SECS) == (None, 1800)


def test_openalex_abstract_is_rebuilt_in_word_order():
    assert openalex_search._abstract({"burnout": [1], "Work": [0], "matters": [2]}) == "Work burnout matters"


def _clean_env(monkeypatch):
    for name in type(settings).model_fields:
        monkeypatch.delenv(name, raising=False)


def test_local_mode_overrides_a_paid_env_file(monkeypatch, tmp_path):
    _clean_env(monkeypatch)
    env = tmp_path / ".env"
    env.write_text(f"LOCAL_LLM_BASE_URL={LOCAL}\nLOCAL_EMBEDDING_MODEL=embeddinggemma:latest\nAPP_MODE=openai\n"
                   "CLAUDE_API_KEY=sk-ant-fake\nOPENAI_API_KEY=sk-fake\nITEM_WRITER_API_KEY=sk-or-fake\n"
                   "CLAUDE_BASE_URL=https://openrouter.ai/api/v1\nAZURE_CLIENT_CERT_PASSWORD=pw\n"
                   "AZURE_OPENAI_API_KEY=fake\nAZURE_TEST_OVERRIDE=true\nAZURE_TEST_SCOPE=all_agents\n"
                   "PERPLEXITY_API_KEY=pplx-fake\nSEARCH_PROVIDER=perplexity\nOPENALEX_API_KEY=oa-fake\n", encoding="utf-8")
    s = type(settings)(_env_file=env)
    assert (s.APP_MODE, s.AZURE_TEST_OVERRIDE, s.SEARCH_PROVIDER) == ("claude", False, "openalex")
    assert (s.CLAUDE_API_KEY, s.OPENAI_API_KEY, s.ITEM_WRITER_API_KEY) == ("local", "local", "local")
    assert (s.AZURE_OPENAI_API_KEY, s.PERPLEXITY_API_KEY, s.CLAUDE_BASE_URL, s.AZURE_CLIENT_CERT_PASSWORD) == ("", "", None, None)
    assert (s.OPENALEX_API_KEY, s.MAPIG_API_KEY, s.DEDUP_THRESHOLD, s.PIPELINE_TIME_BUDGET_SECS) == ("oa-fake", None, 0.913, 14400)
    env.write_text(env.read_text(encoding="utf-8") + "DEDUP_THRESHOLD=0.9\nPIPELINE_TIME_BUDGET_SECS=600\n", encoding="utf-8")
    s = type(settings)(_env_file=env)
    assert (s.DEDUP_THRESHOLD, s.PIPELINE_TIME_BUDGET_SECS) == (0.9, 600)


def test_default_mode_keeps_paid_settings(monkeypatch, tmp_path):
    _clean_env(monkeypatch)
    env = tmp_path / ".env"
    env.write_text("APP_MODE=openai\nOPENAI_API_KEY=sk-fake\nSEARCH_PROVIDER=perplexity\n", encoding="utf-8")
    s = type(settings)(_env_file=env)
    assert (s.APP_MODE, s.OPENAI_API_KEY, s.SEARCH_PROVIDER, s.DEDUP_THRESHOLD, s.PIPELINE_TIME_BUDGET_SECS) == (
        "openai", "sk-fake", "perplexity", 0.85, 1800)


def _fake_ollama(monkeypatch, tags=None, show=None, error=None):
    def urlopen(req, timeout):
        if error:
            raise error
        if req.full_url.endswith("/api/show"):
            model = json.loads(req.data)["model"]
            if show.get(model, {}) is None:
                raise urllib.error.HTTPError(req.full_url, 500, "broken", None, None)
            return io.BytesIO(json.dumps(show.get(model, show.get("*", {}))).encode())
        return io.BytesIO(json.dumps(tags).encode())
    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)


def _tags(*names):
    return {"models": [{"name": f"{n}:latest"} for n in names]}


def test_local_startup_check_names_what_is_missing(local_mode, monkeypatch, caplog):
    _fake_ollama(monkeypatch, error=urllib.error.URLError("refused"))
    with pytest.raises(RuntimeError, match="Check that Ollama runs"):
        main._check_local_models()
    _fake_ollama(monkeypatch, tags=_tags(settings.LOCAL_LLM_MODEL), show={})
    with pytest.raises(RuntimeError, match=settings.LOCAL_EMBEDDING_MODEL):
        main._check_local_models()
    _fake_ollama(monkeypatch, tags=_tags(settings.LOCAL_LLM_MODEL, settings.LOCAL_EMBEDDING_MODEL), show={"*": {"remote_host": "x"}})
    with pytest.raises(RuntimeError, match="remote"):
        main._check_local_models()
    _fake_ollama(monkeypatch, tags=_tags(settings.LOCAL_LLM_MODEL, settings.LOCAL_EMBEDDING_MODEL), show={})
    with caplog.at_level("WARNING", logger="lmaig"):
        main._check_local_models()
    assert "num_ctx" in caplog.text


def test_local_startup_refuses_without_ollama(local_mode, monkeypatch):
    monkeypatch.delenv("MAPIG_SETUP_ENABLED", raising=False)
    _fake_ollama(monkeypatch, error=urllib.error.URLError("refused"))
    with pytest.raises(RuntimeError, match="Check that Ollama runs"):
        with TestClient(main.app):
            pass


def test_healthz_is_unchanged_by_default(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_LLM_BASE_URL", None)
    assert main.healthz() == {"status": "ok", "mode": settings.APP_MODE}


def test_healthz_names_the_local_model(local_mode, monkeypatch):
    monkeypatch.setattr(main, "_LOCAL_MODELS", [{"name": "m", "in_use": True, "long_prompts": True}])
    assert main.healthz()["local_model"] == settings.LOCAL_LLM_MODEL
    assert main.healthz()["local_models"] == main._LOCAL_MODELS


def test_startup_lists_installed_chat_models(local_mode, monkeypatch):
    llm, emb = f"{settings.LOCAL_LLM_MODEL}:latest", f"{settings.LOCAL_EMBEDDING_MODEL}:latest"
    _fake_ollama(monkeypatch, tags={"models": _tags(settings.LOCAL_LLM_MODEL, settings.LOCAL_EMBEDDING_MODEL, "other", "cloud", "broken", "old-embed")["models"] + [{}]}, show={
        llm: {"capabilities": ["completion"], "parameters": "num_ctx                        32768"},
        emb: {"capabilities": ["embedding"], "parameters": "num_ctx 2048"},
        "other:latest": {"capabilities": ["completion"], "parameters": "num_ctx 8192"},
        "cloud:latest": {"capabilities": ["completion"], "remote_host": "https://ollama.com"},
        "broken:latest": None, "old-embed:latest": {"parameters": ""}})
    assert main._check_local_models() == [
        {"name": settings.LOCAL_LLM_MODEL, "in_use": True, "long_prompts": True},
        {"name": "other", "in_use": False, "long_prompts": False}]


def test_low_evidence_warning_reaches_the_screen(local_mode, monkeypatch):
    _fake_ollama(monkeypatch, tags=_tags(settings.LOCAL_LLM_MODEL, settings.LOCAL_EMBEDDING_MODEL), show={})
    output = types.SimpleNamespace(audit=types.SimpleNamespace(warnings=[]))
    output.model_dump = lambda mode: {"warnings": output.audit.warnings}

    async def astream(state, config):
        yield {"retrieve_node": {"evidence": []}}
        yield {"finalize_node": {"final_output": output}}

    with TestClient(main.app) as client:
        main.app.state.graph = types.SimpleNamespace(astream=astream)
        body = client.post("/v1/generate-items-stream", json=_request().model_dump(mode="json")).text
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert any(e["type"] == "log" and "found 0 evidence chunks" in e["message"] for e in events)
    assert "found 0 evidence chunks" in events[-1]["data"]["warnings"][0]
