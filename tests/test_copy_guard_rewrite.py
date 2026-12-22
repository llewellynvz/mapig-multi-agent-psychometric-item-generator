import json
import time
from types import SimpleNamespace

import pytest

from backend import graph
from backend.agents import deduplicator, derivative_guard, persona_validator, pfa_estimator, pfa_pruning, validator
from backend.agents.llm_utils import TokenUsage
from backend.schemas import (
    DraftItem,
    FacetDefinition,
    FacetMapperResponse,
    FactorLoading,
    ItemWriterResponse,
    MetaEditorResponse,
    PFAResult,
    RevisionPlan,
    UserRequest,
)

FACETS = ("Vigor", "Dedication", "Absorption")
COPY = "My garden feeds me on rainy days."


@pytest.fixture(autouse=True)
def _invented_library(tmp_path, monkeypatch):
    path = tmp_path / "library.json"
    path.write_text(json.dumps({"Invented scale": [COPY]}), encoding="utf-8")
    monkeypatch.setattr(derivative_guard, "DEFAULT_LIBRARY_PATH", path)


def _item(text, facet):
    return DraftItem(item_text=text, construct_name="Work engagement", rationale="Targets the facet.", facet_name=facet)


def _items():
    return [_item(f"{f} original item {i}", f) for f in FACETS for i in range(3)]


def _mapping():
    return FacetMapperResponse(
        is_unidimensional=False,
        facets=[
            FacetDefinition(facet_name=f, facet_description=f"{f} description", exclusions="not the others", target_item_count=3)
            for f in FACETS
        ],
        theoretical_basis="Schaufeli et al. (2006) UWES",
    )


def _state(items):
    return {
        "user_request": UserRequest(
            construct_name="Work engagement", construct_definition="A positive work-related state of mind with three facets.",
            target_population="Employees", response_scale="7-point frequency", item_count=9,
        ),
        "facet_mapping": _mapping(),
        "draft_items": items,
        "evidence": [],
        "validation_results": [],
    }


def _guard_on(monkeypatch):
    monkeypatch.setattr(graph.settings, "APP_MODE", "claude")
    monkeypatch.setattr(graph.settings, "DERIVATIVE_GUARD_ENABLED", True)
    monkeypatch.setattr(graph.settings, "DEDUP_ENABLED", False)


def _fake_writer(monkeypatch, make_items):
    calls = []

    def fake(request, evidence, facet_mapping=None, quota=None, **kwargs):
        calls.append(quota)
        usage = TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15, model_name="claude-opus-4-6")
        return ItemWriterResponse(items=make_items(quota)), usage

    monkeypatch.setattr(graph, "write_items", fake)
    return calls


def _pfa(items):
    return PFAResult(
        embedding_model="test", n_items=len(items), n_factors=3, factor_recovery_rate=1.0,
        loadings=[
            FactorLoading(item_index=i, item_text=it.item_text, loadings=[0.5, 0.1, 0.1], parent_factor=0,
                          primary_loading=0.5, primary_factor=0, is_well_loaded=True)
            for i, it in enumerate(items)
        ],
    )


def test_meta_editor_copy_is_rewritten_not_deleted(monkeypatch):
    _guard_on(monkeypatch)
    revised = _items()
    revised[3] = _item(COPY, "Dedication")
    monkeypatch.setattr(graph, "revise_items", lambda **kw: (
        MetaEditorResponse(revision_plan=RevisionPlan(summary="ok"), revised_items=revised),
        TokenUsage(total_tokens=100, model_name="claude-opus-4-6"),
    ))
    calls = _fake_writer(monkeypatch, lambda quota: [_item(f"Fresh {f} item", f) for f, n in quota.items() for _ in range(n)])

    out = graph.meta_editor_node(_state(_items()))

    texts = [it.item_text for it in out["draft_items"]]
    assert COPY not in texts and "Fresh Dedication item" in texts
    assert [it.facet_name for it in out["draft_items"]] == [f for f in FACETS for _ in range(3)]
    assert calls == [{"Dedication": 1}]
    assert out["tokens_by_model"] == {"claude-opus-4-6": 115}


def test_writer_returning_too_few_leaves_copy_for_final_check(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    _fake_writer(monkeypatch, lambda quota: [])

    token_update = graph._guard_items(items, _state(items), {})
    assert items[3].item_text == COPY

    final = graph.finalize_node(_state(items))["final_output"].final_items
    assert len(final) == 8 and COPY not in [it.item_text for it in final]
    assert token_update["tokens_by_model"]["claude-opus-4-6"] > 0


def test_finalize_rescores_pfa_on_shipped_items(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    shipped = _items()
    scored = _items()
    scored[0] = _item("Item text before expert revision", "Vigor")
    seen = []

    def fake_run_pfa(items, facet_mapping=None, **kwargs):
        seen.append([it.item_text for it in items])
        return _pfa(items)

    monkeypatch.setattr(pfa_estimator, "run_pfa", fake_run_pfa)
    state = {**_state(shipped), "pfa_pruning_result": _pfa(scored)}

    out = graph.finalize_node(state)

    assert seen == [[it.item_text for it in shipped]]
    assert out["final_output"].pfa_result is out["pfa_pruning_result"]
    assert [ld.item_text for ld in out["pfa_pruning_result"].loadings] == seen[0]
    assert out["final_output"].audit.model_info["embedding_model"] == "test"

    seen.clear()
    unchanged = graph.finalize_node({**_state(shipped), "pfa_pruning_result": _pfa(shipped)})
    assert seen == [] and unchanged["pfa_pruning_result"].loadings[0].item_text == shipped[0].item_text


def test_expert_revision_copy_is_rewritten(monkeypatch):
    _guard_on(monkeypatch)
    revised = _items()
    revised[4] = _item(COPY, "Dedication")
    monkeypatch.setattr(graph, "revise_items", lambda **kw: (
        MetaEditorResponse(revision_plan=RevisionPlan(summary="ok", edits=[]), revised_items=revised),
        TokenUsage(total_tokens=100, model_name="claude-sonnet-4-5"),
    ))
    calls = _fake_writer(monkeypatch, lambda quota: [_item(f"Fresh {f} item", f) for f, n in quota.items() for _ in range(n)])
    consensus = SimpleNamespace(consensus_revisions=SimpleNamespace(edits=["edit"]))

    out = graph.expert_revision_node({**_state(_items()), "expert_consensus": consensus})

    assert COPY not in [it.item_text for it in out["draft_items"]]
    assert calls == [{"Dedication": 1}]


def test_guard_logs_name_the_instrument_but_never_the_texts(monkeypatch, caplog):
    _guard_on(monkeypatch)
    near_copy = "My garden feeds me on rainy nights."
    items = _items()
    items[3] = _item(near_copy, "Dedication")
    state = _state(items)

    def failing(*args, **kwargs):
        raise RuntimeError(f"bad reply: {near_copy}")

    monkeypatch.setattr(graph, "write_items", failing)
    graph._guard_items(items, state, {})
    graph.finalize_node(state)

    assert "Invented scale" in caplog.text and "ratio" in caplog.text
    assert "rainy" not in caplog.text


def test_guard_stops_between_rounds_when_time_runs_out(monkeypatch):
    _guard_on(monkeypatch)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    state = {**_state(items), "_start_time": time.time()}
    calls = []

    def slow(*args, **kwargs):
        calls.append(1)
        state["_start_time"] = time.time() - graph._VERCEL_MAX_DURATION + 59
        return ItemWriterResponse(items=[_item(COPY, "Dedication")]), TokenUsage(total_tokens=15, model_name="claude-sonnet-4-5")

    monkeypatch.setattr(graph, "write_items", slow)
    graph._guard_items(items, state, {})

    assert len(calls) == 1


def test_guard_keeps_the_cost_of_a_round_before_a_failing_one(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    replies = iter([ItemWriterResponse(items=[_item(COPY, "Dedication")])])
    usage = TokenUsage(input_tokens=1_000_000, total_tokens=1_000_000, model_name="claude-sonnet-4-6")
    monkeypatch.setattr(graph, "write_items", lambda *args, **kwargs: (next(replies), usage))

    assert graph._guard_items(items, _state(items), {})["cost_usd"]["sonnet"] == pytest.approx(3.0)


def test_editor_changes_to_rationale_and_citations_survive(monkeypatch):
    _guard_on(monkeypatch)
    revised = _items()
    revised[0] = revised[0].model_copy(update={"rationale": "A better rationale.", "evidence_citations": ["doi:1"]})

    kept = graph._keep_unrepeated(_items(), revised, "meta_editor")

    assert (kept[0].rationale, kept[0].evidence_citations) == ("A better rationale.", ["doi:1"])


def test_final_audit_counts_unscored_items_and_unpriced_calls(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)
    scored = graph.ItemValidation(item_index=0, item_text="Scored item", weighted_score=8.0, accept=True, attempt=1,
                                  dimension_scores=[graph.DimensionScore(dimension="clarity", reasoning="", score=8)])
    items = [it.model_copy(update={"validation_result": scored}) for it in _items()[:8]] + _items()[8:]
    state = _state(items)
    clean = graph.finalize_node(_state(items[:8]))["final_output"].audit.warnings
    state.update(graph._accumulate_tokens(state, TokenUsage(total_tokens=10, model_name="gpt-5.2-pro")))

    warnings = graph.finalize_node(state)["final_output"].audit.warnings

    assert any(w.startswith("1 item(s) have no validator score") for w in warnings)
    assert any("partial total" in w for w in warnings)
    assert not any("validator score" in w or "partial total" in w for w in clean)


def test_unscored_items_are_reported_once_and_only_when_they_ship(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    monkeypatch.setattr(graph.settings, "PERSONA_VALIDATOR_ENABLED", False)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    scores = [graph.ItemValidation(item_index=i, item_text=items[i].item_text, dimension_scores=[], weighted_score=8.0,
                                   accept=True, attempt=1) for i in range(8) if i != 3]
    monkeypatch.setattr(validator, "validate_items", lambda **kwargs: (graph.ValidationResponse(validations=scores), TokenUsage()))
    state = _state(items)
    state.update(graph.validation_node(state).update)

    audit = graph.finalize_node(state)["final_output"].audit

    assert [w.split(":")[0] for w in audit.warnings if "validator" in w] == ["1 item(s) have no validator score"]
    assert audit.force_accepted_below_threshold is True


@pytest.mark.parametrize("attempt", [1, 3])
def test_a_validator_outage_is_reported_and_keeps_every_item(monkeypatch, attempt):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    monkeypatch.setattr(graph.settings, "PERSONA_VALIDATOR_ENABLED", True)

    def outage(*args, **kwargs):
        raise ConnectionError("no answer")

    seen_by_personas = []
    monkeypatch.setattr(validator, "validate_items", outage)
    monkeypatch.setattr(pfa_estimator, "run_pfa", outage)
    monkeypatch.setattr(pfa_pruning, "prune_items", outage)
    monkeypatch.setattr(persona_validator, "validate_with_personas", lambda request, items: seen_by_personas.extend(items))
    state = {**_state([_item(f"{f} original item {i}", f) for f in FACETS for i in range(4)]), "validation_attempt": attempt}

    command = graph.validation_node(state)
    state.update(command.update)
    assert command.goto == "reviewers_fanout_node" and len(state["draft_items"]) == len(seen_by_personas) == 12
    state.update(graph.pfa_pruning_node(state))
    final = graph.finalize_node(state)["final_output"]

    assert [it.facet_name for it in final.final_items] == [f for f in FACETS for _ in range(3)]
    assert {(it.validation_result.weighted_score, it.validation_result.accept) for it in final.final_items} == {(graph.UNSCORED_ITEM_SCORE, False)}
    assert ["failed" in w for w in final.audit.warnings if "validat" in w] == [True]
    assert not final.audit.force_accepted_below_threshold and final.audit.validation_model_used is None


def _scored(item, score, index=0):
    return graph.ItemValidation(item_index=index, item_text=item.item_text, dimension_scores=[], weighted_score=score,
                                accept=score >= 7, attempt=1)


@pytest.mark.parametrize("unreplaced_score, forced", [(8.0, []), (6.0, [6.0])])
def test_an_outage_after_a_rewrite_keeps_the_earlier_real_scores(monkeypatch, unreplaced_score, forced):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    monkeypatch.setattr(graph.settings, "PERSONA_VALIDATOR_ENABLED", False)

    def outage(*args, **kwargs):
        raise ConnectionError("no answer")

    monkeypatch.setattr(validator, "validate_items", outage)
    items = _items()
    first_attempt = [_scored(it, {0: 4.0, 1: unreplaced_score}.get(i, 8.0), i) for i, it in enumerate(items)]
    items[0] = _item("Rewritten Vigor item", "Vigor")
    state = {**_state(items), "validation_results": first_attempt, "validation_attempt": 2}

    command = graph.validation_node(state)
    state.update(command.update)
    final = graph.finalize_node(state)["final_output"]

    assert command.goto == "reviewers_fanout_node"
    assert [it.validation_result.weighted_score for it in final.final_items] == [graph.UNSCORED_ITEM_SCORE, unreplaced_score] + [8.0] * 7
    assert (final.audit.force_accepted_below_threshold, final.audit.forced_scores) == (bool(forced), forced)
    assert ["failed" in w for w in final.audit.warnings if "validat" in w] == [True]


def test_spare_items_replace_duplicates_and_copies_before_the_set_is_trimmed(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    monkeypatch.setattr(graph.settings, "DEDUP_ENABLED", True)
    monkeypatch.setattr(deduplicator, "deduplicate_items", lambda items, threshold: (
        [it for it in items if "twin" not in it.item_text], [i for i, it in enumerate(items) if "twin" in it.item_text]))
    seen = []
    monkeypatch.setattr(pfa_estimator, "run_pfa", lambda items, **kwargs: seen.append([it.item_text for it in items]) or _pfa(items))
    scores = {"Vigor one": 9.0, "Vigor one twin": 9.0, "Vigor two": 7.5, "Vigor three": 7.2,
              COPY: 9.0, "Dedication one": 8.0, "Dedication two": 8.0, "Dedication three": 7.2,
              "Absorption weak": 7.1, "Absorption one": 8.0, "Absorption two": 8.0, "Absorption three": 8.0}
    items = [_item(text, FACETS[i // 4]) for i, text in enumerate(scores)]
    items = [it.model_copy(update={"validation_result": _scored(it, scores[it.item_text])}) for it in items]
    nearly_out_of_time = time.time() - graph._VERCEL_MAX_DURATION + 15

    final = graph.finalize_node({**_state(items), "_start_time": nearly_out_of_time})["final_output"]

    shipped = [text for text in scores if text not in ("Vigor one twin", COPY, "Absorption weak")]
    assert [it.item_text for it in final.final_items] == shipped
    assert seen == [shipped] and final.pfa_result is not None


def test_guard_skipped_when_time_is_short(monkeypatch):
    _guard_on(monkeypatch)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    calls = _fake_writer(monkeypatch, lambda quota: [])

    graph._guard_items(items, {**_state(items), "_start_time": time.time() - graph._VERCEL_MAX_DURATION}, {})

    assert calls == [] and items[3].item_text == COPY


def test_failed_rescore_reports_no_recovery_and_warns(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    scored = _items()
    scored[0] = _item("Item text before expert revision", "Vigor")

    def broken(items, facet_mapping=None, **kwargs):
        raise RuntimeError("embedding call failed")

    monkeypatch.setattr(pfa_estimator, "run_pfa", broken)
    out = graph.finalize_node({**_state(_items()), "pfa_pruning_result": _pfa(scored)})

    assert out["pfa_pruning_result"] is None
    assert any("not re-scored" in w for w in out["final_output"].audit.warnings)


def test_rewrite_sees_other_items_and_never_repeats_one(monkeypatch):
    _guard_on(monkeypatch)
    items = _items()
    items[3] = _item(COPY, "Dedication")
    seen_feedback = []

    def fake(request, evidence, facet_mapping=None, quota=None, **kwargs):
        seen_feedback.append(request.human_feedback)
        text = "Vigor original item 0" if len(seen_feedback) == 1 else "Fresh Dedication item"
        return ItemWriterResponse(items=[_item(text, "Dedication")]), TokenUsage(total_tokens=15, model_name="claude-sonnet-4-5")

    monkeypatch.setattr(graph, "write_items", fake)
    graph._guard_items(items, _state(items), {})

    texts = [it.item_text for it in items]
    assert len(texts) == len(set(texts)) and "Fresh Dedication item" in texts and COPY not in texts
    assert "Vigor original item 0" in seen_feedback[0] and COPY not in seen_feedback[0].split("stay in the scale")[1]


def test_regeneration_keeps_old_item_when_replacement_repeats_another(monkeypatch):
    monkeypatch.setattr(graph.settings, "APP_MODE", "claude")
    items = _items()

    def fake(request, evidence, facet_mapping=None, quota=None, **kwargs):
        return ItemWriterResponse(items=[_item("Vigor original item 1", "Vigor")]), TokenUsage(total_tokens=15, model_name="claude-sonnet-4-5")

    monkeypatch.setattr(graph, "write_items", fake)
    out = graph.regenerate_items_node({**_state(items), "failed_item_indices": [0], "validation_results": []})

    assert [it.item_text for it in out["draft_items"]] == [it.item_text for it in items]


def test_meta_editor_revision_that_repeats_an_item_is_undone(monkeypatch):
    _guard_on(monkeypatch)
    before = _items()
    revised = _items()
    revised[1] = _item("Vigor original item 0", "Vigor")
    monkeypatch.setattr(graph, "revise_items", lambda **kw: (
        MetaEditorResponse(revision_plan=RevisionPlan(summary="ok"), revised_items=revised),
        TokenUsage(total_tokens=100, model_name="claude-sonnet-4-5"),
    ))

    out = graph.meta_editor_node(_state(before))

    assert [it.item_text for it in out["draft_items"]] == [it.item_text for it in before]


def test_final_copy_delete_warns_when_a_facet_falls_below_floor(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    items = _items()
    items[3] = _item(COPY, "Dedication")

    final = graph.finalize_node(_state(items))["final_output"]

    assert sum("'Dedication' has 2 item(s) in the final set" in w for w in final.audit.warnings) == 1


def test_a_failed_copy_check_is_named_in_the_audit(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    monkeypatch.setattr(graph, "load_published_library", lambda: json.loads("{broken"))

    final = graph.finalize_node(_state(_items()))["final_output"]

    assert sum("wording check against published items failed" in w for w in final.audit.warnings) == 1


def test_local_mode_exports_no_costs(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    calls = [
        TokenUsage(model_name=name, input_tokens=200_000, output_tokens=50_000, total_tokens=250_000,
                   cache_read_input_tokens=100_000)
        for name in ("claude-opus-4-6", "claude-sonnet-4-6", "gpt-5.2", "gpt-5.4-mini")
    ]
    fields = ("opus_cost", "sonnet_cost", "chatgpt_cost", "openai_cost", "total_cost", "cache_savings_usd")

    def run_audit():
        state = _state(_items())
        for usage in calls:
            state = {**state, **graph._accumulate_tokens(state, usage)}
        return graph.finalize_node(state)["final_output"].audit

    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", None)
    paid = run_audit()
    assert all(getattr(paid, f) is not None for f in fields)
    assert paid.total_cost == pytest.approx(paid.opus_cost + paid.sonnet_cost + paid.chatgpt_cost + paid.openai_cost, abs=0.02)

    monkeypatch.setattr(graph.settings, "LOCAL_LLM_BASE_URL", "http://localhost:11434/v1")
    local = run_audit()
    assert [getattr(local, f) for f in fields] == [None] * len(fields)


def test_short_scale_warns_for_missing_facets_and_count(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    items = [_item("Vigor original item 0", "Vigor"), _item("Vigor original item 1", "Vigor")]

    warnings = graph.finalize_node(_state(items))["final_output"].audit.warnings

    assert any("'Vigor' has 2 item(s) in the final set" in w for w in warnings)
    assert any("'Dedication' has 0 item(s) in the final set" in w for w in warnings)
    assert any("final set has 2 item(s) for 9 requested" in w for w in warnings)


def test_complete_scale_has_no_short_scale_warning(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)

    warnings = graph.finalize_node(_state(_items()))["final_output"].audit.warnings

    assert not any("in the final set" in w or "requested" in w for w in warnings)


def test_unidimensional_mapping_with_facets_gets_no_facet_warning(monkeypatch):
    _guard_on(monkeypatch)
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", False)
    state = _state([_item(f"Untagged item {i}", None) for i in range(9)])
    state["facet_mapping"] = _mapping().model_copy(update={"is_unidimensional": True})

    warnings = graph.finalize_node(state)["final_output"].audit.warnings

    assert not any("in the final set" in w or "requested" in w for w in warnings)
