from backend import graph
from backend.agents import facet_mapper
from backend.agents.llm_utils import TokenUsage
from backend.schemas import FacetDefinition, FacetMapperResponse, UserRequest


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
