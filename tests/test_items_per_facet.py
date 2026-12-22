from backend import graph
from backend.agents import facet_mapper, facet_utils
from backend.agents.facet_utils import MAX_ITEMS_PER_RUN
from backend.agents.llm_utils import TokenUsage
from backend.schemas import DraftItem, FacetDefinition, FacetMapperResponse, UserRequest


def _request(n):
    return UserRequest(
        construct_name="Burnout", construct_definition="Exhaustion, mental distance, cognitive and emotional impairment.",
        target_population="Employees", response_scale="5-point frequency", item_count=n, is_unidimensional=False,
    )


def _mapper_reply(targets):
    return FacetMapperResponse(
        is_unidimensional=len(targets) == 1,
        facets=[
            FacetDefinition(facet_name=f"F{i}", facet_description="Facet description text", exclusions="Not the other facets", target_item_count=t)
            for i, t in enumerate(targets)
        ],
        theoretical_basis="Schaufeli et al. (2020)",
    )


def _run_node(monkeypatch, targets, n):
    monkeypatch.setattr(facet_mapper.settings, "APP_MODE", "claude")
    monkeypatch.setattr(facet_mapper, "invoke_structured_with_usage", lambda *a, **k: (_mapper_reply(targets), TokenUsage()))
    monkeypatch.setattr(facet_mapper, "load_prompt", lambda name: "prompt")
    return graph.facet_mapper_node({"user_request": _request(n), "evidence": []})


def test_each_facet_gets_the_requested_count(monkeypatch):
    out = _run_node(monkeypatch, (2, 1, 1, 1), 3)

    assert [f.target_item_count for f in out["facet_mapping"].facets] == [3, 3, 3, 3]
    assert out["user_request"].item_count == 12


def test_one_facet_keeps_the_requested_count(monkeypatch):
    out = _run_node(monkeypatch, (7,), 5)

    assert out["facet_mapping"].facets[0].target_item_count == 5
    assert out["user_request"].item_count == 5


def test_the_facet_floor_raises_the_total(monkeypatch):
    out = _run_node(monkeypatch, (1, 1, 1), 2)

    assert out["user_request"].item_count == 9
    assert out["audit_warnings"] == []


def test_the_run_limit_lowers_every_facet_evenly(monkeypatch):
    share = MAX_ITEMS_PER_RUN // 4
    out = _run_node(monkeypatch, (1,) * 4, share + 1)

    assert [f.target_item_count for f in out["facet_mapping"].facets] == [share] * 4
    assert out["user_request"].item_count == share * 4
    assert f"{share + 1} items per facet" in out["audit_warnings"][0] and f"each facet gets {share} " in out["audit_warnings"][0]


def test_the_run_limit_wins_over_the_facet_floor(monkeypatch):
    facets = MAX_ITEMS_PER_RUN // 3 + 1
    share = MAX_ITEMS_PER_RUN // facets
    out = _run_node(monkeypatch, (1,) * facets, 3)

    assert (out["user_request"].item_count, out["user_request"].min_items_per_facet) == (share * facets, share)
    assert "minimum of 3 per facet could not be kept" in out["audit_warnings"][0]

    for name in ("DEDUP_ENABLED", "DERIVATIVE_GUARD_ENABLED", "PFA_ENABLED"):
        monkeypatch.setattr(graph.settings, name, False)
    items = [DraftItem(item_text=f"{f.facet_name} item {i}", construct_name="Burnout", rationale="Targets the facet.", facet_name=f.facet_name)
             for f in out["facet_mapping"].facets for i in range(share)]
    final = graph.finalize_node({**out, "draft_items": items, "evidence": []})["final_output"]
    assert len(final.final_items) == share * facets
    assert not any("facet '" in w for w in final.audit.warnings)


def test_the_run_limit_is_50_items():
    assert MAX_ITEMS_PER_RUN == 50


def test_facets_above_the_run_limit_are_left_out(monkeypatch):
    out = _run_node(monkeypatch, (1,) * (MAX_ITEMS_PER_RUN + 2), 5)

    names = [f.facet_name for f in out["facet_mapping"].facets]
    assert names == [f"F{i}" for i in range(MAX_ITEMS_PER_RUN)]
    assert out["user_request"].item_count == MAX_ITEMS_PER_RUN
    assert f"facets: {MAX_ITEMS_PER_RUN + 2}" in out["audit_warnings"][0]
    assert f"Only the first {MAX_ITEMS_PER_RUN} facets are kept" in out["audit_warnings"][0]


def test_a_requested_single_factor_wins_over_the_mapper(monkeypatch):
    monkeypatch.setattr(facet_mapper, "invoke_structured_with_usage", lambda *a, **k: (_mapper_reply((1, 1, 1)), TokenUsage()))
    monkeypatch.setattr(facet_mapper.settings, "APP_MODE", "claude")
    request = _request(5).model_copy(update={"is_unidimensional": True})

    out = graph.facet_mapper_node({"user_request": request, "evidence": []})

    assert out["user_request"].item_count == 5 and out["facet_mapping"].is_unidimensional
    assert [(f.facet_name, f.target_item_count) for f in out["facet_mapping"].facets] == [("Burnout", 5)]
    assert out["facet_mapping"].theoretical_basis == "Schaufeli et al. (2020)"


def test_the_run_limit_holds_for_a_single_factor(monkeypatch):
    monkeypatch.setattr(facet_utils, "MAX_ITEMS_PER_RUN", 20)

    assert _run_node(monkeypatch, (1,), 21)["user_request"].item_count == 20


def test_a_single_factor_ignores_the_floor_and_the_number_of_facets(monkeypatch):
    assert _run_node(monkeypatch, (1,), 2)["user_request"].item_count == 2

    reply = _mapper_reply((1, 1, 1)).model_copy(update={"is_unidimensional": True})
    monkeypatch.setattr(facet_mapper, "invoke_structured_with_usage", lambda *a, **k: (reply, TokenUsage()))
    out = graph.facet_mapper_node({"user_request": _request(4), "evidence": []})
    assert out["user_request"].item_count == 4
