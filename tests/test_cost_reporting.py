import asyncio
import logging
import socket
import time
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel

from backend import graph
from backend.agents import expert_panel, llm_factory, llm_utils, persona_validator
from backend.agents.llm_utils import TokenUsage, _extract_token_usage, add_usage, invoke_structured_with_usage
from backend.pricing import call_cost
from backend.schemas import DimensionScore, DraftItem, ItemValidation, ReviewComment, UserRequest, ValidationResponse


class Answer(BaseModel):
    a: int


def _request():
    return UserRequest(construct_name="Burnout", construct_definition="A state of prolonged exhaustion.",
                       target_population="Nurses", response_scale="5-point frequency", item_count=3)


def _draft():
    return DraftItem(item_text="I feel worn out at the end of the day.", construct_name="Burnout", rationale="Targets exhaustion.")


def _openai_reply(content, prompt=1000, cached=800, written=100, completion=300, reasoning=120, cost=0.0123):
    return {
        "id": "gen-1", "object": "chat.completion", "created": 0, "model": "anthropic/claude-opus-4.6",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {
            "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "completion_tokens_details": {"reasoning_tokens": reasoning},
            "cost": cost,
        },
    }


def _openai_model(replies, name="anthropic/claude-opus-4.6"):
    queue = list(replies)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=queue.pop(0)))
    return ChatOpenAI(model=name, api_key="test", base_url="http://openrouter.invalid/api/v1",
                      http_client=httpx.Client(transport=transport))


def test_openrouter_reply_tokens_and_cost_are_read():
    llm = _openai_model([_openai_reply('{"a": 1}')])
    raw = llm.with_structured_output(Answer, include_raw=True, strict=True).invoke("hi")["raw"]

    usage = _extract_token_usage(raw, "anthropic/claude-opus-4.6")

    assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (1000, 300, 1300)
    assert (usage.cache_read_input_tokens, usage.cache_creation_input_tokens) == (800, 100)
    assert usage.cost_usd == pytest.approx(0.0123)


@pytest.mark.parametrize("bad", ["0.01", -1, float("nan"), float("inf"), True, None])
def test_unusable_billed_cost_is_ignored(bad):
    assert _extract_token_usage(_reply_message("x", bad), "gpt-5.4-mini").cost_usd is None


def test_claude_usage_without_usage_metadata_counts_cache_in_input():
    message = AIMessage(content="hi", response_metadata={"usage": {
        "input_tokens": 200, "output_tokens": 300, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 50}})

    usage = _extract_token_usage(message, "claude-opus-4-6")

    assert (usage.input_tokens, usage.total_tokens) == (1050, 1350)
    assert call_cost(usage)[0] == pytest.approx((200 * 5 + 800 * 0.5 + 50 * 6.25 + 300 * 25) / 1e6)


def test_anthropic_reply_input_includes_cache_reads_and_writes():
    httpx2 = pytest.importorskip("httpx2")
    body = {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-4-6",
            "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 200, "output_tokens": 300,
                      "cache_read_input_tokens": 800, "cache_creation_input_tokens": 50}}
    client = anthropic.Anthropic(api_key="test", max_retries=0, timeout=45, http_client=httpx2.Client(
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200, json=body))))
    llm = ChatAnthropic(model="claude-opus-4-6", api_key="test")
    llm.__dict__["_client"] = client

    usage = _extract_token_usage(llm.invoke("hi"), "claude-opus-4-6")

    assert (usage.input_tokens, usage.output_tokens) == (1050, 300)
    assert (usage.cache_read_input_tokens, usage.cache_creation_input_tokens) == (800, 50)
    assert usage.cost_usd is None


def _usage(name, inp=0, out=0, read=0, write=0, cost=None):
    return TokenUsage(model_name=name, input_tokens=inp, output_tokens=out, total_tokens=inp + out,
                      cache_read_input_tokens=read, cache_creation_input_tokens=write,
                      cost_usd=cost)


def test_openrouter_cost_is_used_as_billed():
    cost, saving = call_cost(_usage("anthropic/claude-opus-4.6", 1050, 300, read=800, write=50, cost=0.0123))
    assert cost == pytest.approx(0.0123)
    assert saving == pytest.approx((800 * 4.5 - 50 * 1.25) / 1e6)


def test_direct_claude_cost_is_net_of_cache():
    cost, _ = call_cost(_usage("claude-opus-4-6", 1050, 300, read=800, write=50))
    assert cost == pytest.approx((200 * 5 + 800 * 0.5 + 50 * 6.25 + 300 * 25) / 1e6)


def test_openai_cost_is_net_of_cache():
    cost, saving = call_cost(_usage("gpt-5.2", 1000, 500, read=200))
    assert cost == pytest.approx((800 * 1.75 + 200 * 0.175 + 500 * 14) / 1e6)
    assert saving == pytest.approx(200 * (1.75 - 0.175) / 1e6)


@pytest.mark.parametrize("name", ["anthropic/claude-sonnet-4.6", "gpt-5.4-mini-2026-03-17", "openai/gpt-5.2", "claude-sonnet-5-5"])
def test_model_names_resolve_to_a_price(name):
    assert call_cost(_usage(name, 100, 10)) is not None


def test_unlisted_model_is_not_priced():
    assert call_cost(_usage("gpt-5.2-pro", 100, 10)) is None


def test_unlisted_model_with_billed_cost_is_priced():
    assert call_cost(_usage("some/other-model", 100, 10, cost=0.5)) == (0.5, 0.0)


@pytest.fixture
def paid(monkeypatch):
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)


def test_calls_are_grouped_and_costed(paid):
    state = {"cost_usd": {"sonnet": 1.0}}
    big = _usage("gpt-5.2", 1000, 500)
    small = _usage("gpt-5.4-mini", 2000, 100)

    first = graph._accumulate_tokens(state, big)
    second = graph._accumulate_tokens({**state, **first}, small)

    assert state["cost_usd"] == {"sonnet": 1.0}
    assert second["cost_usd"]["sonnet"] == 1.0
    assert second["cost_usd"]["chatgpt"] == pytest.approx(call_cost(big)[0])
    assert second["cost_usd"]["openai"] == pytest.approx(call_cost(small)[0])


def test_unpriced_call_adds_no_cost_and_is_logged(paid, caplog):
    with caplog.at_level(logging.WARNING):
        out = graph._accumulate_tokens({"cost_usd": {}}, _usage("gpt-5.2-pro", 100, 10))
    assert out["cost_usd"] == {"unpriced": 1}
    assert "COST_UNPRICED model=gpt-5.2-pro" in caplog.text


def test_local_mode_adds_no_cost(monkeypatch):
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", "http://localhost:11434/v1")
    out = graph._accumulate_tokens({"cost_usd": {}}, _usage("claude-sonnet-4-6", 100, 10))
    assert out["cost_usd"] == {}


def test_tokens_are_recorded_under_the_name_of_each_model():
    state = {}
    for usage in (_usage("gemma4-e2b-mapig", 100, 10), _usage("claude-opus-4-6", 5, 5), _usage("gemma4-e2b-mapig", 1, 1), _usage("fallback")):
        state = {**state, **graph._accumulate_tokens(state, usage)}
    assert state["tokens_by_model"] == {"gemma4-e2b-mapig": 112, "claude-opus-4-6": 10}


@pytest.mark.parametrize("decision", ["accept", "revise"])
def test_critic_call_reaches_the_audit(monkeypatch, decision):
    monkeypatch.setattr(graph.settings, "APP_MODE", "openai")
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)
    monkeypatch.setattr(graph.settings, "RULE_BASED_CRITIC_ENABLED", False)
    llm = _openai_model([_openai_reply(f'{{"decision": "{decision}", "reason": "The wording is clear."}}')])
    monkeypatch.setattr(llm_factory, "get_chat_model_for_agent", lambda *args, **kwargs: llm)
    comment = ReviewComment(type="content", issue="xxx", severity=2)

    command = graph.critic_node({"user_request": _request(), "content_comments": [comment], "_start_time": time.time()})

    assert command.goto == ("meta_editor_node" if decision == "revise" else "pfa_pruning_node")
    assert command.update["tokens_by_model"] == {"anthropic/claude-opus-4.6": 1300}
    assert command.update["cost_usd"]["opus"] == pytest.approx(0.0123)


def test_add_usage_keeps_every_field_and_the_first_real_name():
    total = add_usage(TokenUsage(), _usage("gpt-5.4-mini", 10, 5, read=2, write=1, cost=0.1))
    total = add_usage(total, _usage("gpt-5.4-mini", 1, 1, cost=0.2))

    assert total.model_name == "gpt-5.4-mini"
    assert (total.input_tokens, total.output_tokens, total.total_tokens) == (11, 6, 17)
    assert (total.cache_read_input_tokens, total.cache_creation_input_tokens) == (2, 1)
    assert total.cost_usd == pytest.approx(0.3)


def test_add_usage_ignores_an_empty_usage():
    total = add_usage(_usage("gpt-5.4-mini", 10, 5, cost=0.1), TokenUsage())
    assert (total.total_tokens, total.cost_usd) == (15, 0.1)


def test_add_usage_drops_a_partial_cost():
    total = add_usage(_usage("gpt-5.4-mini", 10, 5, cost=0.1), _usage("gpt-5.4-mini", 10, 5))
    assert total.cost_usd is None


def _helper_call():
    return _usage("gpt-5.4-mini", 10, 5, cost=0.01)


def test_expert_panel_total_keeps_the_helper_model(monkeypatch):
    monkeypatch.setattr(expert_panel.settings, "APP_MODE", "mock")
    monkeypatch.setattr(expert_panel.settings, "EXPERT_PANEL_ENABLED", True)
    monkeypatch.setattr(expert_panel.settings, "EXPERT_PANEL_DEBATE_ROUNDS", 0)
    mock_round1 = expert_panel._run_expert_round1
    monkeypatch.setattr(expert_panel, "_run_expert_round1",
                        lambda *args: (mock_round1(*args)[0], _helper_call()))

    _, usage = expert_panel.run_expert_panel(_request(), [_draft()], [])

    assert (usage.model_name, usage.total_tokens) == ("gpt-5.4-mini", 45)
    assert usage.cost_usd == pytest.approx(0.03)


def test_persona_total_keeps_the_helper_model(monkeypatch):
    monkeypatch.setattr(persona_validator, "_generate_personas_via_llm", lambda request, n: (["p one", "p two"], _helper_call()))
    monkeypatch.setattr(persona_validator, "_rate_items_for_persona",
                        lambda request, persona, items: (persona_validator._PersonaValidatorAgentOutput(persona_label=persona), _helper_call()))

    _, usage = persona_validator.validate_with_personas(_request(), [_draft()], n_personas=2)

    assert (usage.model_name, usage.total_tokens) == ("gpt-5.4-mini", 45)
    assert usage.cost_usd == pytest.approx(0.03)


def _reply_message(content, cost):
    return AIMessage(content=content,
                     usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                     response_metadata={"token_usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": cost}})


class _UnparsedThenJsonModel:
    model_name = "gpt-5.4-mini"

    def with_structured_output(self, schema, **kwargs):
        return SimpleNamespace(invoke=lambda messages: {"parsed": None, "raw": _reply_message("", 0.01)})

    def invoke(self, messages):
        return _reply_message('{"a": 1}', 0.02)


def test_fallback_counts_both_calls(monkeypatch):
    llm = _UnparsedThenJsonModel()
    monkeypatch.setattr(llm_utils.settings, "APP_MODE", "openai")
    monkeypatch.setattr(llm_factory, "get_chat_model", lambda: llm)

    parsed, usage = invoke_structured_with_usage(Answer, [("human", "hi")], use_cache_control=False)

    assert parsed.a == 1
    assert (usage.input_tokens, usage.output_tokens) == (200, 20)
    assert usage.cost_usd == pytest.approx(0.03)


def test_billed_validator_calls_that_failed_are_counted(paid, monkeypatch):
    items = [_draft().model_copy(update={"item_text": f"Distinct item {i}"}) for i in range(3)]
    same_scores = ValidationResponse(validations=[
        ItemValidation(item_index=i, item_text=it.item_text, dimension_scores=[DimensionScore(dimension="clarity", score=8)],
                       weighted_score=8.0, accept=True, attempt=1) for i, it in enumerate(items)])
    replies = [{"parsed": same_scores, "raw": _reply_message("", 0.01)}, {"parsed": None, "raw": _reply_message("no scores", 0.02)}]
    model = SimpleNamespace(model_name="gpt-5.4-mini", with_structured_output=lambda *args, **kwargs: SimpleNamespace(
        invoke=lambda messages: replies.pop(0)))
    monkeypatch.setattr(llm_factory, "get_claude_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(graph.settings, "APP_MODE", "openai")
    monkeypatch.setattr(graph.settings, "AZURE_TEST_OVERRIDE", False)
    monkeypatch.setattr(graph.settings, "PERSONA_VALIDATOR_ENABLED", False)

    out = graph.validation_node({"user_request": _request(), "draft_items": items, "_start_time": time.time()}).update

    assert replies == [] and graph.VALIDATION_FAILED in out["audit_warnings"]
    assert out["tokens_by_model"] == {"gpt-5.4-mini": 220} and out["validation_models"] == [""]
    assert out["cost_usd"]["openai"] == pytest.approx(0.03)


@pytest.mark.parametrize("second_call, tokens, cost", [
    (lambda self, messages: _reply_message("no decision", 0.02), 220, 0.03),
    (lambda self, messages: 1 / 0, 110, 0.01),
])
def test_a_billed_critic_call_without_a_usable_reply_is_counted(paid, monkeypatch, second_call, tokens, cost):
    monkeypatch.setattr(_UnparsedThenJsonModel, "invoke", second_call)
    monkeypatch.setattr(graph.settings, "APP_MODE", "openai")
    monkeypatch.setattr(graph.settings, "RULE_BASED_CRITIC_ENABLED", False)
    monkeypatch.setattr(llm_factory, "get_chat_model_for_agent", lambda *args, **kwargs: _UnparsedThenJsonModel())
    comment = ReviewComment(type="content", issue="xxx", severity=2)

    out = graph.critic_node({"user_request": _request(), "content_comments": [comment], "_start_time": time.time()}).update

    assert "fallback used" in out["stop_reason"]
    assert out["tokens_by_model"] == {"gpt-5.4-mini": tokens}
    assert out["cost_usd"]["openai"] == pytest.approx(cost)


def test_a_full_offline_run_reports_the_cost(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("offline test")))
    monkeypatch.setattr(graph.settings, "APP_MODE", "mock")
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)
    monkeypatch.setattr(graph.settings, "SEARCH_PROVIDER", "openalex")
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    real_write = graph.write_items
    writer_calls = []

    def costed_write(*args, **kwargs):
        writer_calls.append(1)
        return real_write(*args, **kwargs)[0], _usage("claude-sonnet-4-6", 100_000, 20_000)

    monkeypatch.setattr(graph, "write_items", costed_write)
    app = graph.build_graph(MemorySaver())

    out = asyncio.run(app.ainvoke({"user_request": _request()}, config={"configurable": {"thread_id": "cost"}}))

    per_call = 100_000 * 3 / 1e6 + 20_000 * 15 / 1e6
    assert out["final_output"].audit.sonnet_cost == pytest.approx(len(writer_calls) * per_call)
    assert out["final_output"].audit.total_cost == out["final_output"].audit.sonnet_cost
    assert out["final_output"].audit.model_info["tokens_by_model"] == {"claude-sonnet-4-6": len(writer_calls) * 120_000}
    assert out["final_output"].audit.validation_model_used is None
