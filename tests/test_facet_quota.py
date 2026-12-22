import time
from types import SimpleNamespace

import pytest

from backend import graph
from backend.agents import item_writer, pfa_pruning, validator
from backend.agents.llm_utils import TokenUsage
from backend.agents.prompt_loader import load_prompt
from backend.schemas import (
    DimensionScore,
    DraftItem,
    FacetDefinition,
    FacetMapperResponse,
    ItemValidation,
    ItemWriterResponse,
    UserRequest,
    ValidationResponse,
)

FACETS = ("Personal", "Work", "Client")


def _item(text, facet):
    return DraftItem(item_text=f"{text} item text", construct_name="Burnout", rationale="Targets the facet.", facet_name=facet)


def _mapping(targets=(3, 3, 3), unidimensional=False):
    return FacetMapperResponse(
        is_unidimensional=unidimensional,
        facets=[
            FacetDefinition(facet_name=f, facet_description=f"{f} burnout description", exclusions="not the others", target_item_count=t)
            for f, t in zip(FACETS, targets)
        ],
        theoretical_basis="Kristensen et al. (2005) CBI",
    )


def _request(n=9):
    return UserRequest(
        construct_name="Burnout", construct_definition="A state of prolonged exhaustion with three facets.",
        target_population="Human-service workers", response_scale="5-point frequency", item_count=n,
    )


def _fake_writer(monkeypatch, replies):
    calls = []

    def fake(schema, messages, **kwargs):
        payload = messages[1][1]
        calls.append(payload)
        return ItemWriterResponse(items=replies[len(calls) - 1]), TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)

    monkeypatch.setattr(item_writer, "invoke_structured_with_usage", fake)
    monkeypatch.setattr(item_writer.settings, "APP_MODE", "claude")
    return calls


def test_balanced_quota_sums_to_item_count():
    assert item_writer.balanced_quota(_mapping(), 12) == {"Personal": 4, "Work": 4, "Client": 4}
    assert item_writer.balanced_quota(_mapping(), 10) == {"Personal": 4, "Work": 3, "Client": 3}
    assert item_writer.balanced_quota(_mapping((4, 4, 4)), 9) == {"Personal": 3, "Work": 3, "Client": 3}


def test_short_facet_is_topped_up_with_a_facet_only_call(monkeypatch):
    first = [_item(f"P{i}", "Personal") for i in range(2)] + [_item(f"W{i}", "Work") for i in range(4)] + [_item(f"C{i}", "Client") for i in range(3)]
    top_up = [_item("P extra", "Personal")]
    calls = _fake_writer(monkeypatch, [first, top_up])

    resp, usage = item_writer.write_items(_request(9), [], facet_mapping=_mapping())

    counts = item_writer.facet_quota_for(resp.items, _mapping())
    assert counts["Personal"] == 3
    assert len(calls) == 2
    assert "'facet_name': 'Personal'" in calls[1] and "'facet_name': 'Work'" not in calls[1]
    assert usage.total_tokens == 30


def test_no_top_up_when_quota_met(monkeypatch):
    first = [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    calls = _fake_writer(monkeypatch, [first])
    item_writer.write_items(_request(9), [], facet_mapping=_mapping())
    assert len(calls) == 1


def test_overgenerated_targets_match_requested_count(monkeypatch):
    first = [_item(f"{f}{i}", f) for f in FACETS for i in range(4)]
    calls = _fake_writer(monkeypatch, [first])
    monkeypatch.setattr(item_writer.settings, "PFA_OVERGENERATE_FACTOR", 1.3)
    item_writer.write_items(_request(9), [], facet_mapping=_mapping(), overgenerate=True)
    assert "'target_item_count': 4" in calls[0] and "'target_item_count': 3" not in calls[0]
    assert "'item_count': 12" in calls[0]


def test_unidimensional_mapping_keeps_old_behaviour(monkeypatch):
    first = [_item(f"U{i}", None) for i in range(5)]
    calls = _fake_writer(monkeypatch, [first])
    resp, _ = item_writer.write_items(_request(5), [], facet_mapping=_mapping((5, 1, 1), unidimensional=True))
    assert len(calls) == 1 and len(resp.items) == 5


def test_regeneration_quota_and_assignment_keep_facets():
    mapping = _mapping()
    replaced = [_item("P old", "Personal"), _item("C old", "Client")]
    assert item_writer.facet_quota_for(replaced, mapping) == {"Personal": 1, "Client": 1}
    new = [_item("C new", "client"), _item("P new", "Personal")]
    out = item_writer.assign_by_facet(replaced, new)
    assert [o.item_text for o in out] == ["P new item text", "C new item text"]


def test_assignment_keeps_old_item_when_writer_returns_too_few():
    replaced = [_item("P old", "Personal"), _item("W old", "Work")]
    out = item_writer.assign_by_facet(replaced, [_item("W new", "Work")])
    assert [o.item_text for o in out] == ["P old item text", "W new item text"]


def test_balanced_quota_respects_floor():
    assert item_writer.balanced_quota(_mapping((1, 1, 7)), 9, floor=3) == {"Personal": 3, "Work": 3, "Client": 3}


def test_regeneration_quota_fills_unmatched_items():
    replaced = [_item("P old", "Personal"), _item("X old", "Unknown facet")]
    assert item_writer.regeneration_quota(replaced, _mapping()) == {"Personal": 1, "Work": 1}
    assert item_writer.regeneration_quota(replaced, _mapping(unidimensional=True)) is None


def test_writer_facet_names_become_mapping_names(monkeypatch):
    first = [_item(f"{f}{i}", f.upper() + " ") for f in FACETS for i in range(3)]
    _fake_writer(monkeypatch, [first])
    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping())
    assert {it.facet_name for it in resp.items} == set(FACETS)


def test_quality_gate_restores_facet_floor():
    from backend.graph import _restore_facet_floor_at_gate

    items = [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    scores = [8, 4.5, 4.0, 8, 8, 8, 8, 8, 8]
    validations = [SimpleNamespace(item_index=i, weighted_score=s) for i, s in enumerate(scores)]
    passing = [v for v in validations if v.weighted_score >= 5.0]
    kept = _restore_facet_floor_at_gate(validations, passing, items, 3, _mapping())
    assert [v.item_index for v in kept] == list(range(9))
    assert _restore_facet_floor_at_gate(validations, passing, items, 3, _mapping(unidimensional=True)) == passing


def test_items_restored_at_the_gate_are_reported_as_forced(monkeypatch):
    items = [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    scores = [8.0, 4.5, 4.0] + [8.0] * 6
    validations = [
        ItemValidation(item_index=i, item_text=items[i].item_text, weighted_score=s, accept=s >= 7, attempt=3,
                       dimension_scores=[DimensionScore(dimension="clarity", reasoning="", score=8)])
        for i, s in enumerate(scores)
    ]
    monkeypatch.setattr(validator, "validate_items", lambda **kwargs: (ValidationResponse(validations=validations), TokenUsage()))
    state = {"user_request": _request(9), "facet_mapping": _mapping(), "draft_items": items, "validation_attempt": 3}

    out = graph.validation_node(state).update

    assert len(out["draft_items"]) == 9
    assert out["force_accepted_below_threshold"] is True and out["forced_scores"] == [4.5, 4.0]


def test_validation_gives_up_after_150_seconds_up_to_a_half_hour_budget():
    assert [graph._validation_bail_after(b) for b in (300, 900, 1800)] == [150, 150, 150]
    assert graph._validation_bail_after(14_400) == 1200
    assert graph._validation_bail_after(200) == 100


def test_pruning_keeps_the_facets_at_the_requested_number(monkeypatch):
    items = [_item(f"P{i}", "Personal") for i in range(6)] + [_item(f"W{i}", "Work") for i in range(6)]
    mapping = _mapping((5, 5))
    loadings = [SimpleNamespace(item_index=i, primary_loading=0.3 if it.facet_name == "Work" else 0.7,
                                is_well_loaded=True, facet_name=it.facet_name) for i, it in enumerate(items)]
    monkeypatch.setattr(pfa_pruning, "_uva_redundancy_scores", lambda items: {})
    monkeypatch.setattr(pfa_pruning, "run_pfa", lambda pool, **kw: SimpleNamespace(
        loadings=[SimpleNamespace(**{**vars(loadings[items.index(it)]), "item_index": i}) for i, it in enumerate(pool)],
        fit_verdict=None, factor_recovery_rate=None, rmsr=None))
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    monkeypatch.setattr(graph.settings, "DEDUP_ENABLED", False)

    out = graph.pfa_pruning_node({"draft_items": items, "user_request": _request(10), "facet_mapping": mapping})

    assert item_writer.facet_quota_for(out["draft_items"], mapping) == {"Personal": 5, "Work": 5}


def test_fallback_trim_drops_a_low_item_before_an_unscored_one():
    low = SimpleNamespace(weighted_score=4.5)
    items = [SimpleNamespace(facet_name="Personal", validation_result=v) for v in (None, low, SimpleNamespace(weighted_score=8.0))]

    assert graph._fallback_trim_to_target(items, 2, [])[1] == [1]


def test_top_up_stops_when_too_little_time_is_left(monkeypatch):
    first = [_item("P0", "Personal")]
    calls = _fake_writer(monkeypatch, [first, []])

    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping(), deadline=time.time() + 59)

    assert len(calls) == 1 and len(resp.items) == 1


def _reversed(text):
    return _item(text, "Personal").model_copy(update={"polarity": "-"})


@pytest.mark.parametrize("constraints, polarity", [(["Avoid idioms", "Positively keyed only"], "+"), (["Avoid idioms"], "-")])
def test_only_the_positive_keying_rule_decides_about_the_writers_labels(monkeypatch, constraints, polarity):
    monkeypatch.setattr(graph, "write_items", lambda *args, **kwargs: (ItemWriterResponse(items=[_reversed("P0")]), TokenUsage()))
    request = _request(9).model_copy(update={"constraints": constraints, "human_feedback": "Include reverse-keyed items"})

    out = graph.item_writer_node({"user_request": request, "facet_mapping": _mapping()})

    assert out["draft_items"][0].polarity == polarity


def test_every_reset_label_is_counted_in_one_warning(monkeypatch):
    first = [_reversed("P0"), _item("P1", "Personal")] + [_item(f"{f}{i}", f) for f in ("Work", "Client") for i in range(3)]
    calls = _fake_writer(monkeypatch, [first, [_reversed("Top-up")], [_reversed("Copy rewrite")], [_reversed("Regenerated")]])
    copies = iter([[(1, "Published text", "Scale", 0.9)], []])
    monkeypatch.setattr(graph, "find_derivative_items", lambda *args: next(copies))
    monkeypatch.setattr(graph, "load_published_library", dict)
    monkeypatch.setattr(graph, "_check_item_diversity", lambda items: None)
    monkeypatch.setattr(graph.settings, "DERIVATIVE_GUARD_ENABLED", True)
    for name in ("DEDUP_ENABLED", "PFA_ENABLED"):
        monkeypatch.setattr(graph.settings, name, False)
    request = _request(9).model_copy(update={"constraints": ["Positively keyed only"]})
    state = {"user_request": request, "facet_mapping": _mapping(), "failed_item_indices": [0], "reverse_labels": 7}

    state.update(graph.item_writer_node(state))
    state.update(graph.regenerate_items_node(state))
    final = graph.finalize_node(state)["final_output"]

    assert len(calls) == 4 and state["tokens_by_model"] == {"": 60}
    assert {it.polarity for it in final.final_items} == {"+"} and len(final.final_items) == 9
    assert [w.split(" item(s)")[0] for w in final.audit.warnings if "reverse-keyed" in w] == ["4"]


def test_the_prompts_leave_no_opening_for_reverse_keyed_items():
    assert "reverse-coded" in load_prompt("item_writer.md") and "explicitly requests" not in load_prompt("item_writer.md")


def test_exact_duplicate_is_dropped_and_its_facet_topped_up(monkeypatch):
    first = [_item("P0", "Personal"), _item("P0", "Personal"), _item("P1", "Personal")] + [_item(f"{f}{i}", f) for f in ("Work", "Client") for i in range(3)]
    calls = _fake_writer(monkeypatch, [first, [_item("P2", "Personal")]])

    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping())

    texts = [it.item_text for it in resp.items]
    assert len(texts) == len(set(texts)) == 9
    assert len(calls) == 2 and "'facet_name': 'Personal'" in calls[1]


def test_top_up_duplicating_an_existing_item_is_not_added(monkeypatch):
    first = [_item("P0", "Personal"), _item("P1", "Personal")] + [_item(f"{f}{i}", f) for f in ("Work", "Client") for i in range(3)]
    calls = _fake_writer(monkeypatch, [first, [_item("P1", "Personal")], [_item("P1", "Personal")]])

    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping())

    texts = [it.item_text for it in resp.items]
    assert len(texts) == len(set(texts)) == 8
    assert len(calls) == 1 + item_writer.TOP_UP_ROUNDS


def test_second_top_up_round_fills_a_writer_that_returned_almost_nothing(monkeypatch):
    first = [_item("V0", "Personal")]
    second = [_item("V1", "Personal")]
    third = [_item(f"{f}{i}", f) for f in FACETS for i in range(3) if (f, i) not in {("Personal", 0), ("Personal", 1)}]
    calls = _fake_writer(monkeypatch, [first, second, third])

    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping())

    assert item_writer.facet_quota_for(resp.items, _mapping()) == {"Personal": 3, "Work": 3, "Client": 3}
    assert len(calls) == 3


def test_single_facet_first_draft_is_topped_up_to_the_requested_count(monkeypatch):
    calls = _fake_writer(monkeypatch, [[_item("U0", None)], [_item(f"U{i}", None) for i in range(1, 5)]])

    resp, _ = item_writer.write_items(_request(5), [], facet_mapping=_mapping((5, 1, 1), unidimensional=True))

    assert len(resp.items) == 5 and len(calls) == 2 and "'item_count': 4" in calls[1]


def test_single_facet_top_up_targets_the_requested_count_not_the_overgenerated_one(monkeypatch):
    calls = _fake_writer(monkeypatch, [[_item(f"U{i}", None) for i in range(5)]])
    monkeypatch.setattr(item_writer.settings, "PFA_OVERGENERATE_FACTOR", 1.3)

    item_writer.write_items(_request(5), [], facet_mapping=_mapping((5, 1, 1), unidimensional=True), overgenerate=True)

    assert "'item_count': 6" in calls[0] and len(calls) == 1


def test_pruning_drops_items_with_no_mapped_facet_first(monkeypatch):
    empty = SimpleNamespace(loadings=[], fit_verdict=None, factor_recovery_rate=None, rmsr=None)
    monkeypatch.setattr(pfa_pruning, "run_pfa", lambda items, **kw: empty)
    monkeypatch.setattr(pfa_pruning, "_uva_redundancy_scores", lambda items: {})
    items = [_item(f"N{i}", None) for i in range(2)] + [_item("G0", "Personal}],")] + [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]

    kept, dropped, _ = pfa_pruning.prune_items(items, _mapping(), target_count=9, min_per_facet=3)

    assert [it.facet_name for it in kept] == [f for f in FACETS for _ in range(3)]
    assert sorted(dropped) == [0, 1, 2]


def test_fallback_trim_drops_unlabelled_items_past_the_floor():
    from backend.graph import _fallback_trim_to_target

    items = [_item(f"N{i}", None) for i in range(3)] + [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    scores = [SimpleNamespace(item_index=i, weighted_score=9.0 if i < 3 else 5.0) for i in range(12)]

    kept, dropped = _fallback_trim_to_target(items, 9, scores, min_per_facet=3)

    assert sorted(dropped) == [0, 1, 2] and all(it.facet_name for it in kept)


def test_fallback_trim_drops_a_garbled_facet_name_when_given_the_mapping():
    from backend.graph import _fallback_trim_to_target

    items = [_item("G0", "Personal}],")] + [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    scores = [SimpleNamespace(item_index=i, weighted_score=9.0 if i == 0 else 5.0) for i in range(10)]

    kept, dropped = _fallback_trim_to_target(items, 9, scores, min_per_facet=3, facet_mapping=_mapping())

    assert dropped == [0] and len(kept) == 9


def test_fallback_after_pruning_uses_each_item_own_validation_score(monkeypatch):
    items = [_item(f"{f}{i}", f) for f in FACETS for i in range(4)]
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", True)
    monkeypatch.setattr(pfa_pruning, "prune_items", lambda items, **kw: (items[1:], [0], None))
    scores = [SimpleNamespace(item_index=i, weighted_score=1.0 if i in (4, 8) else 9.0) for i in range(12)]
    state = {"draft_items": items, "user_request": _request(10), "facet_mapping": _mapping((4, 3, 3)), "validation_results": scores}

    out = graph.pfa_pruning_node(state)

    assert sorted(out["pfa_dropped_indices"]) == [0, 4]
    assert [it.item_text for it in out["draft_items"]] == [it.item_text for i, it in enumerate(items) if i not in (0, 4)]


def test_pruning_floor_matches_facet_names_ignoring_case_and_spaces(monkeypatch):
    items = [_item("P0", " personal ")] + [_item(f"{f}{i}", f) for f in FACETS for i in range(3)]
    loadings = [SimpleNamespace(item_index=i, primary_loading=0.3 if i == 1 else 0.7, is_well_loaded=True, facet_name=it.facet_name)
                for i, it in enumerate(items)]
    result = SimpleNamespace(loadings=loadings, fit_verdict=None, factor_recovery_rate=None, rmsr=None)
    monkeypatch.setattr(pfa_pruning, "run_pfa", lambda items, **kw: result)
    monkeypatch.setattr(pfa_pruning, "_uva_redundancy_scores", lambda items: {})

    kept, dropped, _ = pfa_pruning.prune_items(items, _mapping(), target_count=9, min_per_facet=3)

    assert dropped == [1] and len(kept) == 9


@pytest.mark.parametrize("pruning", [True, False])
def test_a_short_facet_is_not_made_up_from_another_facet(monkeypatch, pruning):
    items = [_item(f"{f}{i}", f) for f, n in zip(FACETS, (7, 3, 5)) for i in range(n)]
    monkeypatch.setattr(graph.settings, "PFA_ENABLED", pruning)
    monkeypatch.setattr(graph.settings, "DEDUP_ENABLED", False)
    monkeypatch.setattr(pfa_pruning, "_uva_redundancy_scores", lambda items: {})
    monkeypatch.setattr(pfa_pruning, "run_pfa", lambda items, **kw: SimpleNamespace(
        fit_verdict=None, factor_recovery_rate=None, rmsr=None,
        loadings=[SimpleNamespace(item_index=i, primary_loading=i / 100, is_well_loaded=True, facet_name=it.facet_name)
                  for i, it in enumerate(items)]))
    state = {"draft_items": items, "user_request": _request(15), "facet_mapping": _mapping((5, 5, 5)), "evidence": [],
             "audit_warnings": ["facet 'Work' has 1 item(s) after dedup (floor 3); 2 recoverable"]}

    state.update(graph.pfa_pruning_node(state))
    kept = [it.item_text for it in state["draft_items"]]
    final = graph.finalize_node({**state, "pfa_pruning_result": None})["final_output"]

    assert kept == [it.item_text for it in (items[2:] if pruning else items)]
    assert item_writer.facet_quota_for(final.final_items, _mapping()) == {"Personal": 5, "Work": 3, "Client": 5}
    assert [w for w in final.audit.warnings if "facet '" in w] == ["facet 'Work' has 3 item(s) in the final set (requested: 5, minimum: 3)"]


def test_single_facet_regeneration_is_not_topped_up(monkeypatch):
    calls = _fake_writer(monkeypatch, [[_item("U0", None)]])
    request = _request(2).model_copy(update={"previous_items": ["old a", "old b"]})

    item_writer.write_items(request, [], facet_mapping=_mapping((5, 1, 1), unidimensional=True))

    assert len(calls) == 1


def test_distinct_non_latin_items_are_all_kept(monkeypatch):
    first = [DraftItem(item_text=t, construct_name="Burnout", rationale="Targets the facet.", facet_name=f)
             for t, f in zip(["我感到筋疲力尽。", "我每天都很累。", "工作让我疲惫。", "我对工作感到厌倦。", "客户让我精疲力竭。", "与客户打交道让我疲惫。",
                              "我早上起床时很累。", "下班后我感到空虚。", "帮助客户耗尽了我的精力。"], [f for f in FACETS for _ in range(3)])]
    _fake_writer(monkeypatch, [first])

    resp, _ = item_writer.write_items(_request(9), [], facet_mapping=_mapping())

    assert len(resp.items) == 9
    assert item_writer.duplicate_key("我感到筋疲力尽！") == item_writer.duplicate_key("我感到筋疲力尽。")


def test_duplicate_key_keeps_vowel_signs_and_folds_punctuation():
    key = item_writer.duplicate_key
    assert key("कि") != key("की") and key("मैं") != key("में")
    assert key("I feel drained at work.") == key("i feel DRAINED, at work!")
    assert key("أشعر بالإرهاق") != key("أشعر بالتعب")
