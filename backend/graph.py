from __future__ import annotations
import logging

import asyncio
import concurrent.futures
import datetime as _dt
import os as _os
import time as _time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional

from typing_extensions import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from backend.agents.sanitizer import (
    check_construct_definition_coherence,
    sanitize_user_request,
)
from backend.agents.bias_reviewer import review_bias
from backend.agents.critic import _downgrade_construct_level_bias, decide as critic_decide
from backend.agents.facet_utils import facet_key
from backend.agents.item_writer import assign_by_facet, regeneration_quota, write_items
from backend.agents.linguistic_reviewer import review_linguistic
from backend.agents.meta_editor import DISCARDED_PASS_PREFIX, revise_items
from backend.agents.retrieval_agent import retrieve_evidence
from backend.agents.correlation_estimator import EmbeddingsUnavailable
from backend.agents.llm_utils import TokenUsage
from backend.pricing import call_cost
from backend.schemas import (
    AbbreviatedRequest,
    AuditMetadata,
    DimensionScore,
    DraftItem,
    EvidenceChunk,
    ExpertConsensus,
    FacetMapperResponse,
    FinalOutput,
    IterationSnapshot,
    ItemValidation,
    MetaEditorResponse,
    PersonaValidationResponse,
    PFAResult,
    ReviewComment,
    RevisionPlan,
    UserRequest,
    ValidationResponse,
)
from backend.settings import settings
from backend.logging_utils import step
from backend.agents.web_surfer import surf as web_surf
from backend.agents.content_reviewer import review_content

logger = logging.getLogger("lmaig")


def _accumulate_tokens(state: GraphState, usage: TokenUsage) -> dict:
    """Accumulate token usage into appropriate GraphState counters.

    Args:
        state: Current graph state
        usage: Token usage from LLM call

    Returns:
        Dict with updated token counters and per-group cost in USD
    """
    model_name = usage.model_name.lower()
    opus_tokens = state.get("opus_tokens_used", 0)
    sonnet_tokens = state.get("sonnet_tokens_used", 0)
    openai_tokens = state.get("openai_tokens_used", 0)
    chatgpt_tokens = state.get("chatgpt_tokens_used", 0)
    cost_usd = dict(state.get("cost_usd") or {})

    # Accumulate cache metrics
    cache_read = state.get("cache_read_tokens", 0) + getattr(usage, "cache_read_input_tokens", 0)
    cache_creation = state.get("cache_creation_tokens", 0) + getattr(usage, "cache_creation_input_tokens", 0)

    if "opus" in model_name:
        group = "opus"
        opus_tokens += usage.total_tokens
    elif "sonnet" in model_name or "claude" in model_name:
        group = "sonnet"
        sonnet_tokens += usage.total_tokens
    elif ("gpt" in model_name or "openai" in model_name) and "mini" not in model_name:
        group = "chatgpt"
        chatgpt_tokens += usage.total_tokens
    elif "gpt" in model_name or "openai" in model_name:
        group = "openai"
        openai_tokens += usage.total_tokens
    else:
        # Unknown model - add to sonnet as fallback
        group = "sonnet"
        sonnet_tokens += usage.total_tokens

    if usage.total_tokens and not settings.LOCAL_LLM_BASE_URL:
        priced = call_cost(usage)
        if priced is None:
            logger.warning("COST_UNPRICED model=%s tokens=%d", usage.model_name, usage.total_tokens)
        else:
            cost_usd[group] = cost_usd.get(group, 0.0) + priced[0]
            cost_usd["saved"] = cost_usd.get("saved", 0.0) + priced[1]

    return {
        "opus_tokens_used": opus_tokens,
        "sonnet_tokens_used": sonnet_tokens,
        "openai_tokens_used": openai_tokens,
        "chatgpt_tokens_used": chatgpt_tokens,
        "cost_usd": cost_usd,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
    }


def _should_validate_items(
    linguistic_comments: List[ReviewComment],
    bias_comments: List[ReviewComment],
    content_comments: List[ReviewComment],
) -> bool:
    """Decide if full Opus validation is needed based on review feedback.

    Cost optimization: Skip expensive Opus validation when items clearly pass reviews.

    Args:
        linguistic_comments: Linguistic reviewer feedback
        bias_comments: Bias reviewer feedback
        content_comments: Content reviewer feedback

    Returns:
        True if validation needed, False to skip
    """
    all_comments = linguistic_comments + bias_comments + content_comments

    # No comments at all → skip validation (items are clean!)
    if len(all_comments) == 0:
        logger.info("Smart validation: No review comments → skipping Opus validation (cost savings!)")
        return False

    # Only minor comments (severity ≤ 2) → skip validation
    max_severity = max((c.severity for c in all_comments), default=0)
    if max_severity <= 2:
        logger.info(f"Smart validation: Only minor issues (max severity {max_severity}) → skipping Opus validation")
        return False

    # High-severity issues (≥ 3) → full validation required
    logger.info(f"Smart validation: {len(all_comments)} comments with max severity {max_severity} → running Opus validation")
    return True


class GraphState(TypedDict, total=False):
    # Inputs / identifiers
    user_request: UserRequest
    thread_id: str
    run_id: str
    timestamp_utc: str

    # Working artifacts
    evidence: List[EvidenceChunk]
    facet_mapping: Optional[FacetMapperResponse]
    draft_items: List[DraftItem]
    linguistic_comments: List[ReviewComment]
    bias_comments: List[ReviewComment]
    content_comments: List[ReviewComment]
    revision_plan: Optional[RevisionPlan]
    validation_results: List[ItemValidation]
    validation_attempt: int
    failed_item_indices: List[int]

    # Comment history across iterations
    iteration_history: List[IterationSnapshot]

    # Control
    iteration: int
    stop_reason: str

    # Cost tracking (accumulated during run)
    opus_tokens_used: int
    sonnet_tokens_used: int
    openai_tokens_used: int
    chatgpt_tokens_used: int
    cost_usd: Dict[str, float]
    # Phase 10: Whether GPT-5.2 is enabled for analytics
    gpt52_analytics_enabled: bool

    # Prompt caching metrics (accumulated across all agents)
    cache_read_tokens: int
    cache_creation_tokens: int

    # Time budget (Vercel 300s limit)
    _start_time: float  # time.time() set in init_run

    # Phase 14-16: PFA, Expert Panel, Persona Validator
    persona_validation: Optional[PersonaValidationResponse]
    pfa_pruning_result: Optional[PFAResult]
    pfa_dropped_indices: List[int]
    expert_consensus: Optional[ExpertConsensus]

    # Non-fatal user-facing warnings (e.g., construct/definition mismatch)
    audit_warnings: List[str]
    # Whether the validator force-accepted items below threshold (for UI banner)
    force_accepted_below_threshold: bool
    forced_scores: List[float]

    # Output
    final_output: FinalOutput


def _utc_now() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat()


# A local process has no function ceiling, so the budget is generous there.
# On Vercel (which sets VERCEL=1) the function is killed at vercel.json's
# maxDuration of 300s, and the time guards below must see that ceiling or
# they never fire and the whole response is lost.
_VERCEL_MAX_DURATION = 300 if _os.environ.get("VERCEL") else settings.PIPELINE_TIME_BUDGET_SECS


def _remaining_seconds(state: GraphState) -> float:
    """Return seconds remaining in the Vercel function budget."""
    start = state.get("_start_time")
    if not start:
        return _VERCEL_MAX_DURATION  # No tracking — assume full budget
    return max(0.0, _VERCEL_MAX_DURATION - (_time.time() - start))


def _create_abbreviated_request(
    full_request: UserRequest,
    evidence: List[EvidenceChunk] | None = None,
) -> AbbreviatedRequest:
    """Create abbreviated request for reviewers (cost optimization).

    Reviewers don't need: evidence, examples, neighbors, retrieval settings, feedback.
    Reduces payload size by ~60% (~500-800 tokens per reviewer call).

    Args:
        full_request: Complete UserRequest with all fields
        evidence: Optional evidence list to extract cultural context from

    Returns:
        AbbreviatedRequest with only essential fields for review
    """
    # Extract cultural context notes from evidence if available
    cultural_notes = None
    if evidence and full_request.cultural_group:
        cultural_chunks = [
            e.snippet for e in evidence if e.evidence_type == "cultural_context"
        ]
        if cultural_chunks:
            cultural_notes = " ".join(cultural_chunks)

    # Build compact evidence summary for reviewers (~500 tokens)
    evidence_summary = None
    if evidence:
        theories: set[str] = set()
        dimensions: list[str] = []
        boundaries: list[str] = []
        for e in evidence:
            if e.theoretical_model:
                theories.add(e.theoretical_model)
            if e.dimensions:
                for d in e.dimensions:
                    if d not in dimensions:
                        dimensions.append(d)
            if e.evidence_type == "boundary_conditions" and e.snippet:
                boundaries.append(e.snippet[:120])
        parts: list[str] = []
        if theories:
            parts.append(f"Theoretical models: {'; '.join(sorted(theories))}")
        if dimensions:
            parts.append(f"Dimensions: {', '.join(dimensions[:15])}")
        if boundaries:
            parts.append(f"Boundary conditions: {' | '.join(boundaries[:3])}")
        if parts:
            evidence_summary = " // ".join(parts)
            # Cap at ~500 tokens (~2000 chars)
            if len(evidence_summary) > 2000:
                evidence_summary = evidence_summary[:2000] + "..."

    return AbbreviatedRequest(
        construct_name=full_request.construct_name,
        construct_definition=full_request.construct_definition,
        target_population=full_request.target_population,
        cultural_group=full_request.cultural_group,
        response_scale=full_request.response_scale,
        constraints=full_request.constraints,
        construct_exclusions=full_request.construct_exclusions,
        model_provider=full_request.model_provider,
        use_chatgpt_critics=full_request.use_chatgpt_critics,
        cultural_context_notes=cultural_notes,
        evidence_summary=evidence_summary,
    )


def init_run(state: GraphState) -> GraphState:
    """Initialize control fields."""
    with step("init_run", state):
        logger.info("ELAPSED %.0fs at init_run", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        # Sanitize user inputs before any prompt interpolation
        sanitize_user_request(state["user_request"])

        # Detect construct name vs. definition coherence; surface as a warning.
        # Cheap (1 OpenAI embedding call); skipped silently in mock mode or when
        # API key is absent.
        warnings_list: List[str] = []
        try:
            mismatch_warning = check_construct_definition_coherence(state["user_request"])
            if mismatch_warning:
                warnings_list.append(mismatch_warning)
        except Exception as e:
            logger.debug("Construct coherence check raised: %s", e)

        return {
            "iteration": 0,
            "stop_reason": "",
            "linguistic_comments": [],
            "bias_comments": [],
            "content_comments": [],
            "iteration_history": [],
            "revision_plan": None,
            "validation_results": [],
            "validation_attempt": 1,
            "failed_item_indices": [],
            "audit_warnings": warnings_list,
            "force_accepted_below_threshold": False,
            "forced_scores": [],
            "timestamp_utc": state.get("timestamp_utc") or _utc_now(),
            "run_id": state.get("run_id") or str(uuid.uuid4()),
            "_start_time": _time.time(),
            "opus_tokens_used": 0,
            "sonnet_tokens_used": 0,
            "openai_tokens_used": 0,
            "chatgpt_tokens_used": 0,
            "cost_usd": {},
            "gpt52_analytics_enabled": state.get("user_request").use_gpt52_analytics if state.get("user_request") and hasattr(state.get("user_request"), "use_gpt52_analytics") else False,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            # A reused X-Thread-ID restarts from START on top of the previous
            # run's checkpoint; clear results that a skipped node would
            # otherwise leak into this run (e.g. expert_revision_node applying
            # the last run's consensus revisions to new items).
            "persona_validation": None,
            "pfa_pruning_result": None,
            "pfa_dropped_indices": [],
            "expert_consensus": None,
        }


def retrieve_node(state: GraphState) -> GraphState:
    with step("retrieve_node", state):
        logger.info("ELAPSED %.0fs at retrieve_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        # Local sources
        resp = retrieve_evidence(state["user_request"])
        evidence = list(resp.evidence)

        # Perplexity evidence (optional)
        local_count = len(evidence)

        if settings.SEARCH_PROVIDER in {"perplexity", "hybrid"}:
            pplx = web_surf(state["user_request"])
            # dedupe by source_id (not url — same URL can have multiple distinct evidence chunks)
            seen = {e.source_id for e in evidence}
            for e in pplx.evidence:
                if e.source_id not in seen:
                    evidence.append(e)
                    seen.add(e.source_id)
        elif settings.SEARCH_PROVIDER == "openalex":
            from backend.agents.openalex_search import surf_openalex
            seen = {e.source_id for e in evidence}
            for e in surf_openalex(state["user_request"]).evidence:
                if e.source_id not in seen:
                    evidence.append(e)
                    seen.add(e.source_id)

        web_count = len(evidence) - local_count
        logger.info(f"EVIDENCE_DEPTH total={len(evidence)} web={web_count} local={local_count}")
        if len(evidence) < 20:
            logger.warning(f"EVIDENCE_DEPTH_WARNING total={len(evidence)} (minimum recommended: 20)")
        return {"evidence": evidence}


def _check_item_diversity(items: List[DraftItem]) -> None:
    """Log a warning if generated items are too semantically similar.

    Uses the shared settings.EMBEDDING_MODEL to compute pairwise cosine
    similarity.  Non-blocking — warning only.
    """
    if len(items) < 3:
        return
    if settings.APP_MODE == "mock":
        return
    try:
        from openai import OpenAI
        import numpy as np
        if settings.LOCAL_LLM_BASE_URL:
            from backend.agents.correlation_estimator import _embedding_target
            client_kwargs, embedding_model, _ = _embedding_target(None)
        else:
            client_kwargs = {"api_key": settings.OPENAI_API_KEY, "base_url": settings.OPENAI_BASE_URL or "https://api.openai.com/v1"}
            embedding_model = settings.EMBEDDING_MODEL
        client = OpenAI(**client_kwargs)
        texts = [it.item_text for it in items]
        resp = client.embeddings.create(input=texts, model=embedding_model)
        vecs = np.array([d.embedding for d in resp.data])
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1, norms)
        normed = vecs / norms
        sim = normed @ normed.T
        # Mean of upper-triangular (excluding diagonal)
        n = len(texts)
        pairs = []
        for i in range(n):
            for j in range(i + 1, n):
                pairs.append(sim[i, j])
        mean_sim = float(np.mean(pairs))
        if mean_sim > 0.80:
            logger.warning(
                "ITEM_HOMOGENEITY_WARNING mean_pairwise_similarity=%.3f (threshold=0.80). "
                "Items may be synonym variations rather than diverse facets.",
                mean_sim,
            )
        else:
            logger.info("Item diversity check passed: mean_similarity=%.3f", mean_sim)
    except Exception as e:
        logger.debug("Item diversity check skipped: %s", e)


def facet_mapper_node(state: GraphState) -> GraphState:
    """Map construct facets from evidence before item generation."""
    with step("facet_mapper_node", state):
        logger.info("ELAPSED %.0fs at facet_mapper_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        from backend.agents.facet_mapper import map_facets

        request = state["user_request"]
        resp, usage = map_facets(request, state.get("evidence", []))
        token_update = _accumulate_tokens(state, usage)
        total = sum(max(f.target_item_count, request.min_items_per_facet) for f in resp.facets)

        return {
            "facet_mapping": resp,
            "user_request": request.model_copy(update={"item_count": total}),
            **token_update,
        }


def _apply_derivative_guard(
    items: List[DraftItem],
    request: UserRequest,
    evidence: List[EvidenceChunk],
    facet_mapping,
    base_state: dict,
) -> tuple[dict, List[tuple]]:
    """Regenerate items that reproduce published instrument text.

    Mutates ``items`` in place, replacing flagged near-copies with regenerated
    originals. ``base_state`` carries token counters as of the initial item write
    so regeneration usage accumulates on top. Returns (token_update, audit).
    """
    from backend.agents.derivative_guard import find_derivative_items, load_published_library
    from backend.agents.item_writer import merge_replacements, other_items_note, write_items

    library = load_published_library()
    if not library:
        return {}, []

    audit: List[tuple] = []
    acc = dict(base_state)
    token_update: dict = {}

    for attempt in range(settings.DERIVATIVE_GUARD_MAX_RETRIES):
        flagged = find_derivative_items(items, library, settings.DERIVATIVE_GUARD_THRESHOLD)
        if not flagged:
            break
        audit.extend(flagged)
        for (i, match, instrument, ratio) in flagged:
            logger.warning(
                "DERIVATIVE_GUARD attempt=%d ratio=%.3f instrument=%s\n  item=%r\n  match=%r",
                attempt, ratio, instrument, items[i].item_text, match,
            )

        indices = [i for (i, *_rest) in flagged]
        forbidden = "\n".join(f"- {m}" for (_i, m, _inst, _r) in flagged)
        feedback = (
            "ORIGINALITY REGENERATION REQUIRED. Rewrite these items from scratch using "
            "a different angle and wording. Do NOT reproduce these published phrasings:\n"
            + forbidden
        )
        note = other_items_note(items, indices)
        modified = request.model_copy(deep=True)
        modified.human_feedback = feedback + ("\n\n" + note if note else "")
        modified.previous_items = [items[i].item_text for i in indices]
        modified.item_count = len(indices)

        replaced = [items[i] for i in indices]
        resp, usage = write_items(
            modified, evidence, facet_mapping=facet_mapping,
            quota=regeneration_quota(replaced, facet_mapping),
        )
        items[:] = merge_replacements(items, indices, assign_by_facet(replaced, resp.items))

        token_update = _accumulate_tokens(acc, usage)
        acc.update(token_update)

    return token_update, audit


def _keep_unrepeated(before: List[DraftItem], after: List[DraftItem], source: str) -> List[DraftItem]:
    """Undo any revision that makes an item repeat another item of the scale."""
    from backend.agents.item_writer import _unique_items, merge_replacements

    if len(before) != len(after):
        return _unique_items(list(after))
    changed = [i for i, (b, a) in enumerate(zip(before, after)) if b.item_text != a.item_text]
    return merge_replacements(list(before), changed, [after[i] for i in changed], source=source)


def _guard_items(items: List[DraftItem], state: GraphState, token_update: dict) -> dict:
    """Rewrite near-copies of published items in place and add the rewrite tokens to ``token_update``."""
    if settings.APP_MODE == "mock" or not settings.DERIVATIVE_GUARD_ENABLED or not items:
        return token_update
    if _remaining_seconds(state) < 60:
        logger.warning("DERIVATIVE_GUARD skipped: %.0fs left, final check will delete any copy", _remaining_seconds(state))
        return token_update
    try:
        guard_tokens, _audit = _apply_derivative_guard(
            items,
            state["user_request"],
            state.get("evidence", []),
            state.get("facet_mapping"),
            {**state, **token_update},
        )
        return {**token_update, **guard_tokens}
    except Exception as e:  # noqa: BLE001 — guard must never break generation
        logger.warning("DERIVATIVE_GUARD failed: %s", e)
        return token_update


def item_writer_node(state: GraphState) -> GraphState:
    with step("item_writer_node", state):
        logger.info("ELAPSED %.0fs at item_writer_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        # Initial path: over-generate when PFA is enabled so PFA pruning can trim
        # weak items down to the user's requested item_count.
        overgenerate = bool(settings.PFA_ENABLED and settings.PFA_OVERGENERATE_FACTOR > 1.0)
        resp, usage = write_items(
            state["user_request"],
            state.get("evidence", []),
            facet_mapping=state.get("facet_mapping"),
            overgenerate=overgenerate,
        )
        token_update = _accumulate_tokens(state, usage)

        # Derivative guard: regenerate items that reproduce published instrument
        # text (verbatim/near-verbatim) before they flow into validation.
        if resp is not None:
            token_update = _guard_items(resp.items, state, token_update)

        # Non-blocking diversity check (warning only)
        if settings.APP_MODE != "mock" and resp is not None:
            _check_item_diversity(resp.items)

        return {
            "draft_items": resp.items,
            **token_update,
        }


def _clean_validations(validations: List[ItemValidation], n_items: int) -> List[ItemValidation]:
    seen: set[int] = set()
    cleaned: List[ItemValidation] = []
    for v in validations:
        if 0 <= v.item_index < n_items and v.item_index not in seen:
            seen.add(v.item_index)
            cleaned.append(v)
    if len(cleaned) != len(validations):
        logger.warning(
            "VALIDATION_INDEX_CLEANUP kept=%d of %d (out-of-range or duplicate item_index)",
            len(cleaned), len(validations),
        )
    return cleaned


def _attach_validations(items: List[DraftItem], validations: List[ItemValidation]) -> List[DraftItem]:
    """Pin each validation to its item so it survives reordering downstream.

    Pruning, fallback trimming and dedup all drop items, which shifts positions;
    matching by position afterwards pairs items with another item's scores."""
    by_index = {v.item_index: v for v in validations}
    return [
        it.model_copy(update={"validation_result": by_index[i]}) if i in by_index else it
        for i, it in enumerate(items)
    ]


def validation_node(state: GraphState) -> Command[Literal["regenerate_items_node", "reviewers_fanout_node"]]:
    """Validate draft items with LLM-as-judge scoring and route based on results."""
    with step("validation_node", state):
        logger.info("ELAPSED %.0fs at validation_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        from backend.agents.validator import validate_items

        draft_items = state.get("draft_items", [])
        attempt = state.get("validation_attempt", 1)

        resp = None
        usage = None
        max_validation_attempts = 3
        current_attempt = attempt

        while current_attempt <= max_validation_attempts:
            try:
                resp, usage = validate_items(
                    request=state["user_request"],
                    items=draft_items,
                    attempt=current_attempt
                )
                break  # Success — exit retry loop
            except RuntimeError as e:
                if "identical scores" in str(e) and current_attempt < max_validation_attempts:
                    rem_sec = _remaining_seconds(state)
                    logger.warning(
                        f"VALIDATION identical scores on attempt={current_attempt}, "
                        f"retrying with attempt={current_attempt + 1}. Time remaining: {rem_sec:.0f}s"
                    )
                    if rem_sec < 60:
                        logger.error(f"ABORTING VALIDATION RETRY: Only {rem_sec:.0f}s remaining in Vercel budget.")
                        break
                    current_attempt += 1
                    continue  # Retry with next attempt
                else:
                    logger.error(f"VALIDATION error={e}. Force-accepting all items.")
                    break
            except Exception as e:
                logger.error(f"VALIDATION error={e}. Force-accepting all items.")
                break

        if resp is None:
            resp = ValidationResponse(validations=[
                ItemValidation(
                    item_index=i,
                    item_text=item.item_text,
                    dimension_scores=[
                        DimensionScore(dimension="correspondence", reasoning="", score=7),
                        DimensionScore(dimension="distinctiveness", reasoning="", score=7),
                        DimensionScore(dimension="clarity", reasoning="", score=7),
                        DimensionScore(dimension="specificity", reasoning="", score=7),
                    ],
                    weighted_score=7.0,
                    accept=True,
                    attempt=attempt,
                )
                for i, item in enumerate(draft_items)
            ])
            usage = TokenUsage(model_name="fallback")

        # Accumulate token usage
        token_update = _accumulate_tokens(state, usage)

        # Store validation results and determine routing
        # item_index comes from the LLM: drop out-of-range and duplicate
        # entries so every index maps to exactly one draft item. An item left
        # without a validation gets finalize_node's explicit placeholder.
        validation_results = _clean_validations(resp.validations, len(draft_items))
        failed = [v for v in validation_results if not v.accept]
        scored = {v.item_index for v in validation_results}
        unscored_count = sum(1 for i in range(len(draft_items)) if i not in scored)

        def _flag_unscored(update: dict) -> dict:
            """Items the validator never scored reach the reviewers unchecked;
            say so instead of passing them off as validated."""
            if not unscored_count:
                return update
            warning = (
                f"{unscored_count} item(s) were not scored by the validator and "
                "passed the quality gate unchecked."
            )
            logger.warning("QUALITY_GATE_UNSCORED %s", warning)
            return {
                **update,
                "force_accepted_below_threshold": True,
                "audit_warnings": [*state.get("audit_warnings", []), warning],
            }
        max_attempts = 3

        if not failed:
            # All items passed
            logger.info("Validation passed: all items scored >= 7.0")

            # Phase 16: Persona-based ambiguity detection (lightweight, parallel signal)
            persona_resp: Optional[PersonaValidationResponse] = None
            if settings.PERSONA_VALIDATOR_ENABLED and settings.PERSONA_VALIDATOR_PERSONAS > 0:
                try:
                    from backend.agents.persona_validator import validate_with_personas
                    persona_resp, persona_usage = validate_with_personas(
                        state["user_request"],
                        draft_items,
                    )
                    intermediate_state = {**state, **token_update}
                    token_update = _accumulate_tokens(intermediate_state, persona_usage)
                    if persona_resp.flagged_items:
                        logger.info(
                            "PERSONA_VALIDATOR flagged %d items for ambiguity",
                            len(persona_resp.flagged_items),
                        )
                except Exception as e:
                    logger.warning("Persona validator failed: %s", e)
                    persona_resp = None

            return Command(
                update=_flag_unscored({
                    "draft_items": _attach_validations(draft_items, validation_results),
                    "validation_results": validation_results,
                    "persona_validation": persona_resp,
                    **token_update,
                }),
                goto="reviewers_fanout_node"
            )

        rem_sec = _remaining_seconds(state)
        elapsed = _VERCEL_MAX_DURATION - rem_sec
        # Earlier bail-out: each validation+regen pair costs ~60-90s. If we've
        # already burned 150s+ and validation still failed, a third attempt
        # virtually guarantees a Vercel timeout. Force-accept now and let the
        # downstream nodes (reviewers + meta-editor + PFA + finalize) run.
        bail_after = 150 * _VERCEL_MAX_DURATION / 1800
        budget_exhausted = rem_sec < 60 or elapsed > bail_after
        if attempt >= max_attempts or budget_exhausted:
            # Max retries exhausted or time budget low; accept best available
            if rem_sec < 60:
                logger.warning(f"Vercel budget low ({rem_sec:.0f}s left). Skipping item regeneration.")
            elif elapsed > bail_after:
                logger.warning(
                    f"VALIDATION_BAIL_EARLY elapsed={elapsed:.0f}s remaining={rem_sec:.0f}s "
                    f"(attempt={attempt}/{max_attempts}). Force-accepting to leave budget for downstream steps."
                )
            else:
                logger.warning(f"Validation max retries ({max_attempts}) exhausted. Accepting best-scoring items.")

            # Quality gate: filter out items with weighted_score < 5.0
            # These are too poor to send through the review pipeline
            _MIN_FORCE_ACCEPT_SCORE = 5.0
            _PASS_THRESHOLD = 7.0  # the validator's accept threshold; informational
            passing = [v for v in validation_results if v.weighted_score >= _MIN_FORCE_ACCEPT_SCORE]
            filtered_count = len(validation_results) - len(passing)
            force_accepted_below_threshold = False
            forced_scores: List[float] = []
            if filtered_count > 0:
                logger.warning(
                    "QUALITY_GATE_FILTERED dropped=%d items below %.1f threshold (kept %d) all_scores=%s",
                    filtered_count, _MIN_FORCE_ACCEPT_SCORE, len(passing),
                    [round(v.weighted_score, 2) for v in validation_results],
                )
                # If too few survive, keep the top-3 by score
                if len(passing) < 3:
                    passing = sorted(validation_results, key=lambda v: v.weighted_score, reverse=True)[:3]
                    forced_scores = [round(v.weighted_score, 2) for v in passing]
                    force_accepted_below_threshold = any(
                        s < _PASS_THRESHOLD for s in forced_scores
                    )
                    logger.warning(
                        "QUALITY_GATE_FALLBACK forced top-%d items below threshold scores=%s pass_threshold=%.1f",
                        len(passing), forced_scores, _PASS_THRESHOLD,
                    )
                passing = _restore_facet_floor_at_gate(
                    validation_results, passing, draft_items,
                    state["user_request"].min_items_per_facet, state.get("facet_mapping"),
                )
                # Keep surviving items in their original order (the top-3
                # fallback above sorts by score), plus any item that has no
                # validation at all: nothing says it failed, and finalize_node
                # gives it an explicit placeholder.
                by_index = {v.item_index: v for v in validation_results}
                passing_indices = {v.item_index for v in passing}
                kept_indices = [
                    i for i in range(len(draft_items))
                    if i in passing_indices or i not in by_index
                ]
                filtered_items = [draft_items[i] for i in kept_indices]
                # Re-index validations to the kept items' new positions
                reindexed_validations = [
                    by_index[i].model_copy(update={"item_index": new_idx})
                    for new_idx, i in enumerate(kept_indices)
                    if i in by_index
                ]
                return Command(
                    update=_flag_unscored({
                        "draft_items": _attach_validations(filtered_items, reindexed_validations),
                        "validation_results": reindexed_validations,
                        "force_accepted_below_threshold": force_accepted_below_threshold,
                        "forced_scores": forced_scores,
                        **token_update,
                    }),
                    goto="reviewers_fanout_node"
                )

            # No items below 5.0 but some are still below 7.0 — flag them
            below_threshold = [v for v in validation_results if v.weighted_score < _PASS_THRESHOLD]
            force_accepted_below_threshold = bool(below_threshold)
            forced_scores = [round(v.weighted_score, 2) for v in below_threshold]
            if force_accepted_below_threshold:
                logger.warning(
                    "QUALITY_GATE_BELOW_THRESHOLD %d items below pass threshold %.1f scores=%s",
                    len(below_threshold), _PASS_THRESHOLD, forced_scores,
                )
            return Command(
                update=_flag_unscored({
                    "draft_items": _attach_validations(draft_items, validation_results),
                    "validation_results": validation_results,
                    "force_accepted_below_threshold": force_accepted_below_threshold,
                    "forced_scores": forced_scores,
                    **token_update,
                }),
                goto="reviewers_fanout_node"
            )

        # Route to regeneration
        failed_idx_list = [v.item_index for v in failed]
        failed_scores = [round(v.weighted_score, 2) for v in failed]
        logger.info(
            "VALIDATION_RETRY_TRIGGER attempt=%d/%d failed_items=%s failed_scores=%s reason=below_threshold",
            attempt, max_attempts, failed_idx_list, failed_scores,
        )
        logger.info(f"Validation failed: {len(failed)} items below threshold. Attempt {attempt}/{max_attempts}")
        return Command(
            update={
                "validation_results": validation_results,
                "validation_attempt": attempt + 1,
                "failed_item_indices": failed_idx_list,
                **token_update,
            },
            goto="regenerate_items_node"
        )


def regenerate_items_node(state: GraphState) -> GraphState:
    """Regenerate only items that failed validation."""
    with step("regenerate_items_node", state):
        logger.info("ELAPSED %.0fs at regenerate_items_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        from backend.agents.item_writer import merge_replacements, other_items_note, write_items

        validation_results = state.get("validation_results", [])
        draft_items = state.get("draft_items", [])
        failed_indices = state.get("failed_item_indices", [])

        # Get validation feedback for failed items
        failed_validations = [v for v in validation_results if not v.accept]

        # Build feedback context for Item Writer
        feedback_text = "Previous items failed validation:\n"
        for v in failed_validations:
            feedback_text += f"\nItem {v.item_index}: {v.item_text}\n"
            for dim_score in v.dimension_scores:
                feedback_text += f"  - {dim_score.dimension} ({dim_score.score}/10): {dim_score.reasoning}\n"

        failed_indices = [i for i in failed_indices if 0 <= i < len(draft_items)]
        if not failed_indices:
            logger.warning("REGENERATE skipped: no in-range failed item indices")
            return {}

        # Create modified request with feedback
        note = other_items_note(draft_items, failed_indices)
        modified_request = state["user_request"].model_copy(deep=True)
        modified_request.human_feedback = feedback_text + ("\n\n" + note if note else "")
        modified_request.previous_items = [draft_items[i].item_text for i in failed_indices]
        modified_request.item_count = len(failed_indices)

        replaced = [draft_items[i] for i in failed_indices]
        resp, usage = write_items(
            modified_request,
            state.get("evidence", []),
            facet_mapping=state.get("facet_mapping"),
            quota=regeneration_quota(replaced, state.get("facet_mapping")),
        )
        token_update = _accumulate_tokens(state, usage)

        merged_items = merge_replacements(draft_items, failed_indices, assign_by_facet(replaced, resp.items))

        return {
            "draft_items": merged_items,
            **token_update,
        }


def linguistic_review_node(state: GraphState) -> GraphState:
    with step("linguistic_review_node", state):
        logger.info("ELAPSED %.0fs at linguistic_review_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        resp, usage = review_linguistic(
            state["user_request"],
            state.get("draft_items", []),
            iteration=state.get("iteration", 0),
        )
        token_update = _accumulate_tokens(state, usage)
        return {
            "linguistic_comments": resp.comments,
            **token_update,
        }


def bias_review_node(state: GraphState) -> GraphState:
    with step("bias_review_node", state):
        logger.info("ELAPSED %.0fs at bias_review_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        resp, usage = review_bias(
            state["user_request"],
            state.get("draft_items", []),
            iteration=state.get("iteration", 0),
        )
        token_update = _accumulate_tokens(state, usage)
        return {
            "bias_comments": resp.comments,
            **token_update,
        }

def content_review_node(state: GraphState) -> GraphState:
    with step("content_review_node", state):
        logger.info("ELAPSED %.0fs at content_review_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        resp, usage = review_content(
            state["user_request"],
            state.get("draft_items", []),
            iteration=state.get("iteration", 0),
        )
        token_update = _accumulate_tokens(state, usage)
        logger.info("content_review comments=%d", len(resp.comments))
        return {
            "content_comments": resp.comments,
            **token_update,
        }


def reviewers_fanout_node(state: GraphState) -> GraphState:
    """Run all three reviewers in parallel with abbreviated request.

    Cost optimization: Uses AbbreviatedRequest to reduce payload size by ~60%
    (~500-800 tokens per reviewer × 3 reviewers = ~1,500-2,400 tokens saved per iteration).
    """
    with step("reviewers_fanout_node", state):
        logger.info("ELAPSED %.0fs at reviewers_fanout_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        full_request = state["user_request"]
        # Create abbreviated request with cultural context from evidence
        abbreviated_request = _create_abbreviated_request(
            full_request, evidence=state.get("evidence"),
        )
        draft_items = state.get("draft_items", [])
        iteration = state.get("iteration", 0)

        # 1E: Extract previous iteration's comments for iteration awareness
        previous_comments = None
        if iteration > 0:
            history = state.get("iteration_history", [])
            if history:
                last_snap = history[-1]
                previous_comments = {
                    "linguistic": [c.model_dump() for c in last_snap.linguistic_comments],
                    "bias": [c.model_dump() for c in last_snap.bias_comments],
                    "content": [c.model_dump() for c in last_snap.content_comments],
                }

        # Run all three reviewers concurrently with abbreviated request
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            content_future = executor.submit(
                review_content, abbreviated_request, draft_items, iteration, previous_comments
            )
            linguistic_future = executor.submit(
                review_linguistic, abbreviated_request, draft_items, iteration, previous_comments
            )
            bias_future = executor.submit(
                review_bias, abbreviated_request, draft_items, iteration, previous_comments
            )

            # Wait for all to complete and get results
            content_resp, content_usage = content_future.result()
            linguistic_resp, linguistic_usage = linguistic_future.result()
            bias_resp, bias_usage = bias_future.result()

        logger.info(
            "reviewers_fanout: content=%d linguistic=%d bias=%d",
            len(content_resp.comments),
            len(linguistic_resp.comments),
            len(bias_resp.comments),
        )

        # Accumulate token usage per reviewer (each may use a different model)
        token_update = _accumulate_tokens(state, content_usage)
        intermediate = {**state, **token_update}
        token_update = _accumulate_tokens(intermediate, linguistic_usage)
        intermediate = {**intermediate, **token_update}
        token_update = _accumulate_tokens(intermediate, bias_usage)

        return {
            "content_comments": content_resp.comments,
            "linguistic_comments": linguistic_resp.comments,
            "bias_comments": bias_resp.comments,
            **token_update,
        }


def critic_node(state: GraphState) -> Command[Literal["meta_editor_node", "pfa_pruning_node"]]:
    user_request = state.get("user_request")
    model_provider = user_request.model_provider if user_request else "claude"
    use_chatgpt_critics = user_request.use_chatgpt_critics if user_request else False

    decision, reason = critic_decide(
        linguistic_comments=state.get("linguistic_comments", []),
        bias_comments=state.get("bias_comments", []),
        content_comments=state.get("content_comments", []),
        iteration=state.get("iteration", 0),
        model_provider=model_provider,
        use_chatgpt_critics=use_chatgpt_critics,
        iteration_history=state.get("iteration_history", []),
        cultural_group=user_request.cultural_group if user_request else None,
    )

    rem_sec = _remaining_seconds(state)
    if decision == "revise" and rem_sec < 45:
        logger.warning(f"Vercel budget critically low ({rem_sec:.0f}s). Overriding critic decision to finalize.")
        decision = "stop_max_iterations"
        reason += f" [Forced finalize: {rem_sec:.0f}s left]"

    if decision == "revise":
        return Command(
            update={
                "stop_reason": reason,
                "iteration": state.get("iteration", 0) + 1,
            },
            goto="meta_editor_node",
        )

    # accept / stop_max_iterations / needs_human → proceed to PFA pruning then
    # expert panel. A durable human-in-the-loop interrupt needs persistent
    # checkpointing (deferred), so needs_human is surfaced as an audit warning
    # instead of being silently treated as accept.
    update: Dict[str, Any] = {"stop_reason": reason}
    if decision == "needs_human":
        existing_warnings = list(state.get("audit_warnings", []))
        existing_warnings.append(f"Critic flagged this item set for human review: {reason}")
        update["audit_warnings"] = existing_warnings
        logger.warning("CRITIC_NEEDS_HUMAN surfaced as audit warning: %s", reason)
    return Command(
        update=update,
        goto="pfa_pruning_node",
    )


# Time kept back for the nodes after a meta-editor pass so a slow editor call
# can't consume all of it: the critic loop still has PFA pruning, the expert
# panel and finalize ahead of it; the expert-revision pass only has finalize.
_META_EDITOR_RESERVE_SECONDS = 60
_EXPERT_REVISION_RESERVE_SECONDS = 15
_META_EDITOR_MIN_SECONDS = 20


def _meta_editor_budget(state: GraphState, reserve: float) -> Optional[float]:
    """Seconds a meta-editor call may take, retries included; None when too
    little run time is left to attempt one."""
    budget = _remaining_seconds(state) - reserve
    return budget if budget >= _META_EDITOR_MIN_SECONDS else None


def _unchanged_items(state: GraphState, summary: str) -> tuple:
    return (
        MetaEditorResponse(
            revision_plan=RevisionPlan(summary=summary),
            revised_items=state.get("draft_items", []),
        ),
        TokenUsage(model_name="fallback"),
    )


def meta_editor_node(state: GraphState) -> GraphState:
    with step("meta_editor_node", state):
        logger.info("ELAPSED %.0fs at meta_editor_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        # Smart comment filtering: Only pass high-severity comments (≥3) to Meta-Editor
        # This reduces input tokens by 40-60% while preserving critical feedback
        linguistic_comments = state.get("linguistic_comments", [])
        bias_comments = state.get("bias_comments", [])
        content_comments = state.get("content_comments", [])

        # Filter comments by severity threshold (≥3)
        severity_threshold = 3
        filtered_linguistic = [c for c in linguistic_comments if c.severity >= severity_threshold]
        # The critic treats near-identical construct-level bias comments as
        # non-actionable (severity 1); apply the same downgrade to the editor's
        # input. State keeps the originals for the audit trail.
        filtered_bias = [
            c for c in _downgrade_construct_level_bias(list(bias_comments))
            if c.severity >= severity_threshold
        ]
        filtered_content = [c for c in content_comments if c.severity >= severity_threshold]

        # Log filtering effectiveness
        total_comments = len(linguistic_comments) + len(bias_comments) + len(content_comments)
        filtered_total = len(filtered_linguistic) + len(filtered_bias) + len(filtered_content)
        filtered_out = total_comments - filtered_total

        if total_comments > 0:
            reduction_pct = (filtered_out / total_comments) * 100
            logger.info(
                f"Smart comment filtering: {filtered_out}/{total_comments} low-severity comments filtered "
                f"({reduction_pct:.1f}% reduction) - linguistic: {len(linguistic_comments)}->{len(filtered_linguistic)}, "
                f"bias: {len(bias_comments)}->{len(filtered_bias)}, "
                f"content: {len(content_comments)}->{len(filtered_content)}"
            )

        budget = _meta_editor_budget(state, _META_EDITOR_RESERVE_SECONDS)
        if budget is None:
            logger.warning("META_EDITOR skipped: not enough run time left. Returning items unchanged.")
            resp, usage = _unchanged_items(
                state, "Meta-editor skipped: not enough run time left. Items returned unchanged."
            )
        else:
            try:
                resp, usage = revise_items(
                    request=state["user_request"],
                    items=state.get("draft_items", []),
                    linguistic_comments=filtered_linguistic,
                    bias_comments=filtered_bias,
                    content_comments=filtered_content,
                    iteration=state.get("iteration", 0),
                    time_budget_seconds=budget,
                )
            except Exception as e:
                logger.error(f"META_EDITOR failed: {e}. Returning items unchanged.", exc_info=True)
                resp, usage = _unchanged_items(
                    state, f"Meta-editor failed: {type(e).__name__}. Items returned unchanged."
                )

        token_update = _accumulate_tokens(state, usage)
        summary = resp.revision_plan.summary or ""
        if summary.startswith(DISCARDED_PASS_PREFIX):
            token_update["audit_warnings"] = [*state.get("audit_warnings", []), summary]

        # Snapshot current comments before clearing so full history is preserved
        snapshot = IterationSnapshot(
            iteration=state.get("iteration", 0),
            linguistic_comments=linguistic_comments,
            bias_comments=bias_comments,
            content_comments=content_comments,
        )
        history = list(state.get("iteration_history", []))
        history.append(snapshot)

        revised = _keep_unrepeated(state.get("draft_items", []), list(resp.revised_items), "meta_editor")
        token_update = _guard_items(revised, state, token_update)

        return {
            "draft_items": revised,
            "revision_plan": resp.revision_plan,
            "iteration_history": history,
            # Clear comments so each iteration reflects current draft only.
            "linguistic_comments": [],
            "bias_comments": [],
            "content_comments": [],
            **token_update,
        }


def _restore_facet_floor_at_gate(validation_results, passing, draft_items, floor, facet_mapping):
    """Keep the best-scoring dropped items of any facet that the quality gate pushed below the floor."""
    if not facet_mapping or facet_mapping.is_unidimensional or len(facet_mapping.facets) < 2:
        return passing

    def facet_of(v):
        return facet_key(draft_items[v.item_index].facet_name) if 0 <= v.item_index < len(draft_items) else None

    kept = list(passing)
    kept_idx = {v.item_index for v in kept}
    for facet in facet_mapping.facets:
        key = facet_key(facet.facet_name)
        have = sum(1 for v in kept if facet_of(v) == key)
        spare = sorted(
            (v for v in validation_results if v.item_index not in kept_idx and facet_of(v) == key),
            key=lambda v: v.weighted_score,
            reverse=True,
        )
        for v in spare[: max(0, floor - have)]:
            kept.append(v)
            kept_idx.add(v.item_index)
    if len(kept) > len(passing):
        logger.warning("QUALITY_GATE_FACET_FLOOR restored=%d floor=%d", len(kept) - len(passing), floor)
    return sorted(kept, key=lambda v: v.item_index)


def _enforce_facet_floor(
    kept: list,
    original: list,
    dropped_indices: list,
    min_per_facet: int,
) -> tuple[list, list[int], list[str]]:
    """Restore dropped near-duplicates so no facet falls below ``min_per_facet``.

    ``deduplicate_items`` removes near-duplicates without facet bookkeeping, so a
    facet can collapse below its identification floor (3 items) and trigger a
    Heywood case. Re-add the earliest-dropped items of any under-populated facet
    (in original order) until every facet meets the floor. A facet that still
    cannot reach the floor (its pre-dedup count was already below it) surfaces a
    warning. Returns ``(final_items, still_dropped, warnings)``.
    """
    if min_per_facet <= 1 or not dropped_indices:
        return kept, dropped_indices, []

    from backend.agents.item_writer import duplicate_key

    dropped_set = set(dropped_indices)
    kept_texts = {duplicate_key(it.item_text) for it in kept}
    counts: dict[str, int] = {}
    for it in kept:
        key = facet_key(it.facet_name)
        counts[key] = counts.get(key, 0) + 1

    # Match facets on a normalized key but report them by their own name.
    display: dict[str, str] = {}
    for it in original:
        display.setdefault(facet_key(it.facet_name), it.facet_name or "")

    dropped_by_facet: dict[str, list[int]] = {}
    for i in dropped_indices:
        key = facet_key(original[i].facet_name)
        dropped_by_facet.setdefault(key, []).append(i)

    # Include facets that dedup emptied entirely: they are absent from
    # ``counts`` but are the ones most in need of restoring.
    for it in original:
        counts.setdefault(facet_key(it.facet_name), 0)

    restore: list[int] = []
    warnings: list[str] = []
    for key, count in counts.items():
        if count >= min_per_facet:
            continue
        candidates = [
            i for i in dropped_by_facet.get(key, [])
            if duplicate_key(original[i].item_text) not in kept_texts
        ]
        need = min_per_facet - count
        take = candidates[:need]
        restore.extend(take)
        if len(take) < need:
            warnings.append(
                f"facet '{display.get(key) or '(none)'}' has {count} item(s) after dedup "
                f"(floor {min_per_facet}); {len(take)} recoverable — facet remains "
                f"under-identified"
            )

    if not restore:
        return kept, dropped_indices, warnings

    restore_set = set(restore)
    final = [
        it for i, it in enumerate(original)
        if i not in dropped_set or i in restore_set
    ]
    still_dropped = [i for i in dropped_indices if i not in restore_set]
    return final, still_dropped, warnings


def _droppable_position(
    current: list,
    scores: dict[int, float],
    original_index_of: list[int],
    min_per_facet: int,
    is_unidimensional: bool,
    facet_mapping=None,
) -> int | None:
    from backend.agents.pfa_pruning import _unmapped_positions

    free = set() if is_unidimensional else (
        set(_unmapped_positions(current, facet_mapping)) | {i for i, it in enumerate(current) if not it.facet_name}
    )
    facet_counts: dict[str, int] = {}
    for it in current:
        key = facet_key(it.facet_name)
        facet_counts[key] = facet_counts.get(key, 0) + 1
    by_score = sorted(
        range(len(current)),
        key=lambda i: (i not in free, scores.get(original_index_of[i], 0.0)),
    )
    for pos in by_score:
        if is_unidimensional or pos in free or facet_counts.get(facet_key(current[pos].facet_name), 0) > min_per_facet:
            return pos
    return None


def _fallback_trim_to_target(
    items: list,
    target: int,
    validation_results: list,
    min_per_facet: int = 1,
    is_unidimensional: bool = False,
    facet_mapping=None,
) -> tuple[list, list[int]]:
    """Trim items to target count by validator weighted_score when PFA cannot.

    Drops the lowest-scoring items first while never taking a facet below
    ``min_per_facet`` (facet coverage mirrors prune_items, including its
    unidimensional bypass); when every facet is at its floor the trim stops
    short of target. Returns (kept, dropped_indices).
    """
    # Prefer the result pinned to each item: after PFA has pruned, positions
    # in ``items`` no longer line up with validation item_index.
    scores: dict[int, float] = {
        pos: it.validation_result.weighted_score or 0.0
        for pos, it in enumerate(items)
        if getattr(it, "validation_result", None) is not None
    }
    if not scores:
        for v in validation_results:
            idx = getattr(v, "item_index", None)
            if idx is not None:
                scores[idx] = getattr(v, "weighted_score", 0.0) or 0.0

    current = list(items)
    original_index_of = list(range(len(items)))
    dropped: list[int] = []

    while len(current) > target:
        drop_pos = _droppable_position(
            current, scores, original_index_of, min_per_facet, is_unidimensional, facet_mapping
        )
        if drop_pos is None:
            logger.warning(
                "PFA_PRUNING_FALLBACK stopped at %d items (target=%d): every facet is at "
                "its floor of %d",
                len(current), target, min_per_facet,
            )
            break
        dropped.append(original_index_of[drop_pos])
        del current[drop_pos]
        del original_index_of[drop_pos]

    return current, dropped


def _results_at(validation_results, source_index: list[int]) -> list:
    """Validation scores keyed by position in the subset whose original positions are ``source_index``."""
    position_of = {orig: pos for pos, orig in enumerate(source_index)}
    return [
        SimpleNamespace(item_index=position_of[v.item_index], weighted_score=getattr(v, "weighted_score", 0.0))
        for v in validation_results or []
        if getattr(v, "item_index", None) in position_of
    ]


def _dedup_pool(
    items: list,
    min_per_facet: int,
    is_unidimensional: bool,
) -> tuple[list, list[int], list[str]]:
    """Drop near-duplicates from the pre-pruning pool without breaking the facet floor.

    Returns ``(pool, pool_index, warnings)`` where ``pool_index[i]`` is the
    position in ``items`` of ``pool[i]``. Any failure leaves the pool intact.
    """
    unchanged = (list(items), list(range(len(items))), [])
    if not settings.DEDUP_ENABLED or len(items) < 3:
        return unchanged
    try:
        from backend.agents.deduplicator import deduplicate_items

        pool, dropped = deduplicate_items(items, threshold=settings.DEDUP_THRESHOLD)
        warnings: list[str] = []
        if dropped and not is_unidimensional:
            pool, dropped, warnings = _enforce_facet_floor(pool, items, dropped, min_per_facet)
    except Exception as e:  # noqa: BLE001
        logger.warning("PFA_PRUNING_DEDUP failed: %s", e)
        return unchanged
    if dropped:
        logger.info("PFA_PRUNING_DEDUP dropped %d near-duplicate items: %s", len(dropped), dropped)
    dropped_set = set(dropped)
    return pool, [i for i in range(len(items)) if i not in dropped_set], warnings


def pfa_pruning_node(state: GraphState) -> GraphState:
    """Phase 14: Prune over-generated items via PFA, always emit a structural report.

    Drops weakly-loaded items down to user's requested item_count, preserving
    at least one item per facet (multi-dimensional only). Runs after critic
    accept, before expert panel. Bails early if the Vercel budget has run low
    so that expert_panel + finalize can still complete.

    Even when no pruning is needed (items already at target), this node runs a
    PFA pass on the kept set so the UI always receives a structural report —
    pruning skip used to leave `pfa_pruning_result` unset and the PFA panel
    never rendered.
    """
    with step("pfa_pruning_node", state):
        logger.info("ELAPSED %.0fs at pfa_pruning_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        if not settings.PFA_ENABLED:
            logger.info("PFA pruning disabled by settings")
            return {}

        items = state.get("draft_items", [])
        target = state["user_request"].item_count
        min_per_facet = state["user_request"].min_items_per_facet
        is_unidimensional = bool(
            getattr(state.get("facet_mapping"), "is_unidimensional", False)
        )

        # Compute deadline: stop pruning when remaining < PFA_PRUNING_MIN_REMAINING_SECS
        rem = _remaining_seconds(state)
        deadline = _time.time() + rem  # convert remaining → absolute timestamp

        # Skip embedding work entirely if budget is critically low — preserves
        # finalize budget. analytics_dispatch_node will retry PFA later if it
        # still has time.
        if rem < 20:
            logger.warning(
                "PFA_PRUNING_NODE_BUDGET remaining=%.0fs (<20s) — skipping pruning + structural report",
                rem,
            )
            return {}

        # Dedup the over-generated pool first so pruning trims to target from
        # distinct items. Deduping after pruning (finalize still does, as a
        # safety net) shrank runs below the requested item_count.
        pool, pool_index, warnings = _dedup_pool(items, min_per_facet, is_unidimensional)
        kept_positions = set(pool_index)
        dedup_dropped = [i for i in range(len(items)) if i not in kept_positions]
        if len(pool) < target:
            warnings.append(
                f"{len(dedup_dropped)} near-duplicate item(s) removed; {len(pool)} "
                f"distinct items remain of the {target} requested."
            )
        update: dict = {}
        if warnings:
            update["audit_warnings"] = [*state.get("audit_warnings", []), *warnings]

        try:
            from backend.agents.pfa_estimator import run_pfa
            from backend.agents.pfa_pruning import prune_items

            if len(pool) <= target:
                # No pruning needed but still emit a structural report so the UI shows the panel
                logger.info(
                    "PFA pruning skipped: have %d items, target=%d — running PFA pass for structural report",
                    len(pool), target,
                )
                pfa_result = run_pfa(pool, facet_mapping=state.get("facet_mapping"))
                return {
                    **update,
                    "draft_items": pool,
                    "pfa_pruning_result": pfa_result,
                    "pfa_dropped_indices": dedup_dropped,
                }

            kept, dropped, pfa_result = prune_items(
                pool,
                facet_mapping=state.get("facet_mapping"),
                target_count=target,
                deadline=deadline,
                min_per_facet=min_per_facet,
            )
            # prune_items reports positions in ``pool``; map them to ``items``.
            pruned = set(dropped)
            kept_index = [pool_index[i] for i in range(len(pool)) if i not in pruned]
            dropped = [pool_index[i] for i in dropped]
            if len(kept) > target:
                kept, extra_dropped = _fallback_trim_to_target(
                    kept,
                    target,
                    _results_at(state.get("validation_results"), kept_index),
                    min_per_facet,
                    is_unidimensional,
                    state.get("facet_mapping"),
                )
                # The trim reports positions in ``kept``; map them to ``items``.
                dropped = dropped + [kept_index[i] for i in extra_dropped]
                logger.warning(
                    "PFA_PRUNING_FALLBACK trimmed %d items by validation score (PFA loadings unavailable or budget hit)",
                    len(extra_dropped),
                )
            return {
                **update,
                "draft_items": kept,
                "pfa_pruning_result": pfa_result,
                "pfa_dropped_indices": sorted(dedup_dropped + dropped),
            }
        except Exception as e:
            logger.error("PFA pruning failed: %s", e, exc_info=True)
            if len(pool) > target:
                kept, dropped = _fallback_trim_to_target(
                    pool,
                    target,
                    _results_at(state.get("validation_results"), pool_index),
                    min_per_facet,
                    is_unidimensional,
                    state.get("facet_mapping"),
                )
                logger.warning(
                    "PFA_PRUNING_FALLBACK after exception: trimmed %d items by validation score",
                    len(dropped),
                )
                return {
                    **update,
                    "draft_items": kept,
                    "pfa_dropped_indices": sorted(dedup_dropped + [pool_index[i] for i in dropped]),
                }
            return {**update, "draft_items": pool, "pfa_dropped_indices": dedup_dropped}


def expert_panel_node(state: GraphState) -> GraphState:
    """Phase 15: Multi-expert face/content validity panel.

    Three experts (psychometric, domain, localization) rate items independently,
    then a debate round reduces disagreement. Outputs ExpertConsensus + a
    RevisionPlan to be applied by one final meta-editor pass.
    """
    with step("expert_panel_node", state):
        logger.info("ELAPSED %.0fs at expert_panel_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        if not settings.EXPERT_PANEL_ENABLED:
            logger.info("Expert panel disabled by settings")
            return {}

        rem_sec = _remaining_seconds(state)
        gate = settings.EXPERT_PANEL_GATE_SECONDS
        if rem_sec < gate:
            logger.warning(
                "EXPERT_PANEL_BUDGET remaining=%.0fs (<%ds) — skipping to preserve finalize budget",
                rem_sec, gate,
            )
            return {}

        try:
            from backend.agents.expert_panel import run_expert_panel
            # Pass remaining budget so the panel can degrade gracefully (skip
            # debate <15s, partial round-1 <8s) instead of being skipped wholesale.
            # Reserve ~3s for finalize_node downstream.
            time_budget = max(0.0, rem_sec - 3.0)
            consensus, usage = run_expert_panel(
                request=state["user_request"],
                items=state.get("draft_items", []),
                evidence=state.get("evidence", []),
                pfa_result=state.get("pfa_pruning_result"),
                time_budget_seconds=time_budget,
            )
            token_update = _accumulate_tokens(state, usage)
            return {
                "expert_consensus": consensus,
                **token_update,
            }
        except Exception as e:
            logger.error("Expert panel failed: %s", e, exc_info=True)
            return {}


def expert_revision_node(state: GraphState) -> GraphState:
    """Phase 15: Apply expert panel consensus revisions in ONE pass.

    Calls revise_items with phase='expert_revision'. Does NOT re-trigger the
    critic loop. Preserves the existing iteration cap.
    """
    with step("expert_revision_node", state):
        logger.info("ELAPSED %.0fs at expert_revision_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        consensus = state.get("expert_consensus")
        if not consensus or not consensus.consensus_revisions.edits:
            logger.info("Expert revision skipped: no consensus revisions to apply")
            return {}

        budget = _meta_editor_budget(state, _EXPERT_REVISION_RESERVE_SECONDS)
        if budget is None:
            logger.warning("Expert revision skipped: not enough run time left")
            return {}
        try:
            resp, usage = revise_items(
                request=state["user_request"],
                items=state.get("draft_items", []),
                linguistic_comments=[],
                bias_comments=[],
                content_comments=[],
                iteration=state.get("iteration", 0),
                phase="expert_revision",
                expert_consensus_revisions=consensus.consensus_revisions,
                time_budget_seconds=budget,
            )
            token_update = _accumulate_tokens(state, usage)
            logger.info(
                "EXPERT_REVISION applied edits=%d", len(resp.revision_plan.edits)
            )
            revised = _keep_unrepeated(state.get("draft_items", []), list(resp.revised_items), "expert_revision")
            token_update = _guard_items(revised, state, token_update)
            return {
                "draft_items": revised,
                **token_update,
            }
        except Exception as e:
            logger.error("Expert revision failed: %s. Items returned unchanged.", e, exc_info=True)
            return {}


def finalize_node(state: GraphState) -> GraphState:
    # Collect allowlisted sources used (doc refs or urls)
    with step("finalize_node", state):
        logger.info("ELAPSED %.0fs at finalize_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        approved_sources = []
        for e in state.get("evidence", []):
            if e.url_or_docref not in approved_sources:
                approved_sources.append(e.url_or_docref)

        # Attach validation results to items
        draft_items = state.get("draft_items", [])
        validation_results = state.get("validation_results", [])

        # Enrich items with validation data. The validation gate pins each
        # result onto its item; positions in validation_results are stale once
        # pruning has dropped anything, so never match by position here.
        enriched_items = []
        for idx, item in enumerate(draft_items):
            enriched_item = item.model_copy(deep=True)
            if enriched_item.validation_result is None:
                # LLM skipped this item — create a placeholder validation
                logger.warning("FINALIZE_MISSING_VALIDATION item_index=%d — creating placeholder", idx)
                enriched_item.validation_result = ItemValidation(
                    item_index=idx,
                    item_text=item.item_text,
                    dimension_scores=[
                        DimensionScore(dimension="correspondence", reasoning="Validation unavailable", score=5),
                        DimensionScore(dimension="distinctiveness", reasoning="Validation unavailable", score=5),
                        DimensionScore(dimension="clarity", reasoning="Validation unavailable", score=5),
                        DimensionScore(dimension="specificity", reasoning="Validation unavailable", score=5),
                    ],
                    weighted_score=5.0,
                    accept=False,
                    attempt=state.get("validation_attempt", 1),
                )
            enriched_items.append(enriched_item)

        model_info = {"mode": settings.APP_MODE}
        if settings.APP_MODE == "azure":
            model_info.update(
                {
                    "azure_deployment": settings.AZURE_OPENAI_DEPLOYMENT,
                    "api_version": settings.AZURE_OPENAI_API_VERSION,
                    "endpoint": settings.AZURE_OPENAI_ENDPOINT,
                }
            )

        opus_tokens = state.get("opus_tokens_used", 0)
        costs = state.get("cost_usd") or {}
        opus_cost = costs.get("opus", 0.0)
        sonnet_cost = costs.get("sonnet", 0.0)
        chatgpt_cost = costs.get("chatgpt", 0.0)
        openai_cost = costs.get("openai", 0.0)
        total_cost = opus_cost + sonnet_cost + chatgpt_cost + openai_cost

        cache_read = state.get("cache_read_tokens", 0)
        cache_creation = state.get("cache_creation_tokens", 0)
        cache_savings = costs.get("saved", 0.0)
        if cache_read > 0 or cache_creation > 0:
            logger.info(
                "CACHE_METRICS cache_read_tokens=%d cache_creation_tokens=%d estimated_savings=$%.4f",
                cache_read, cache_creation, cache_savings,
            )

        # Determine if smart validation was used
        from backend.agents.validator import _use_smart_validation
        smart_val_enabled = _use_smart_validation()
        validation_model = None
        if smart_val_enabled and state.get("validation_attempt", 1) == 1:
            # First attempt with smart validation: used Sonnet (unless all items passed)
            # Check if Opus was actually used by looking at token usage
            if opus_tokens > 0:
                validation_model = "opus"  # Fallback to Opus occurred
            else:
                validation_model = "sonnet"  # Sonnet was sufficient
        elif state.get("validation_attempt", 1) > 1:
            validation_model = "opus"  # Retries always use Opus
        else:
            validation_model = "opus"  # Smart validation disabled, always Opus

        # Update audit with validation metadata and cost tracking
        audit = AuditMetadata(
            thread_id=state.get("thread_id", "unknown"),
            run_id=state.get("run_id", "unknown"),
            timestamp_utc=state.get("timestamp_utc", _utc_now()),
            iteration_count=state.get("iteration", 0),
            stop_reason=state.get("stop_reason", ""),
            model_info=model_info,
            approved_sources=approved_sources,
            validation_attempts=state.get("validation_attempt", 1),
            validation_failures=len([v for v in validation_results if not v.accept]),
            opus_cost=round(opus_cost, 2) if opus_cost > 0 else None,
            sonnet_cost=round(sonnet_cost, 2) if sonnet_cost > 0 else None,
            openai_cost=round(openai_cost, 2) if openai_cost > 0 else None,
            chatgpt_cost=round(chatgpt_cost, 2) if chatgpt_cost > 0 else None,
            total_cost=round(total_cost, 2) if total_cost > 0 else None,
            smart_validation_used=smart_val_enabled,
            validation_model_used=validation_model,
            cache_read_tokens=cache_read if cache_read > 0 else None,
            cache_savings_usd=round(cache_savings, 4) if cache_savings > 0 else None,
            force_accepted_below_threshold=bool(state.get("force_accepted_below_threshold")),
            forced_scores=list(state.get("forced_scores", [])),
            warnings=list(state.get("audit_warnings", [])),
        )

        # Phase 03.1: Extract review feedback from GraphState for complete metadata export
        # Aggregate comments from all iterations (iteration_history) + final iteration
        user_request = state.get("user_request")
        iteration_history = state.get("iteration_history", [])

        linguistic_feedback = []
        bias_feedback = []
        content_feedback = []
        for snap in iteration_history:
            linguistic_feedback.extend(snap.linguistic_comments)
            bias_feedback.extend(snap.bias_comments)
            content_feedback.extend(snap.content_comments)
        # Include final iteration's comments (not yet snapshotted)
        linguistic_feedback.extend(state.get("linguistic_comments", []))
        bias_feedback.extend(state.get("bias_comments", []))
        content_feedback.extend(state.get("content_comments", []))

        # Last-resort PFA fallback: if pfa_pruning_node was skipped (e.g., due
        # to budget), run PFA inline here so the panel always has data to show.
        # This is the third safety net — pruning, parallel-analytics, and
        # finalize all attempt to populate pfa_result.
        pfa_result_for_output = state.get("pfa_pruning_result")
        if (
            pfa_result_for_output is None
            and settings.PFA_ENABLED
            and len(enriched_items) >= 3
        ):
            try:
                from backend.agents.pfa_estimator import run_pfa
                pfa_result_for_output = run_pfa(
                    enriched_items,
                    facet_mapping=state.get("facet_mapping"),
                )
                logger.info(
                    "FINALIZE_PFA_FALLBACK ran inline PFA — verdict=%s recovery=%s",
                    pfa_result_for_output.fit_verdict,
                    pfa_result_for_output.factor_recovery_rate,
                )
            except Exception as e:
                logger.warning("FINALIZE_PFA_FALLBACK failed: %s", e)
                pfa_result_for_output = None

        # Fix: drop near-duplicate items (embedding cosine > threshold) before
        # final output. The meta-editor only catches exact-string duplicates, so
        # near-duplicates from the item writer (esp. under overlapping facets)
        # previously shipped straight through.
        deduped_items = enriched_items
        dedup_dropped: List[int] = []
        if settings.DEDUP_ENABLED and len(enriched_items) >= 3:
            try:
                from backend.agents.deduplicator import deduplicate_items
                deduped_items, dedup_dropped = deduplicate_items(
                    enriched_items, threshold=settings.DEDUP_THRESHOLD,
                )
                if dedup_dropped:
                    logger.warning(
                        "FINALIZE_DEDUP dropped %d near-duplicate items: %s",
                        len(dedup_dropped), dedup_dropped,
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning("FINALIZE_DEDUP failed: %s", e)

        # Fix: enforce the per-facet minimum item floor after dedup. Dedup
        # removes near-duplicates without facet bookkeeping, so a facet can
        # collapse below its identification floor (3 items → Heywood case).
        # Restore dropped items for under-populated facets and surface a warning.
        dedup_warnings: List[str] = []
        if (
            settings.DEDUP_ENABLED
            and dedup_dropped
            and not bool(getattr(state.get("facet_mapping"), "is_unidimensional", False))
        ):
            try:
                _min_per_facet = int(getattr(user_request, "min_items_per_facet", 3) or 3)
                deduped_items, dedup_dropped, dedup_warnings = _enforce_facet_floor(
                    deduped_items, enriched_items, dedup_dropped, _min_per_facet,
                )
                for w in dedup_warnings:
                    logger.warning("FINALIZE_FACET_FLOOR: %s", w)
            except Exception as e:  # noqa: BLE001
                logger.warning("FINALIZE_FACET_FLOOR failed: %s", e)

        if dedup_warnings:
            audit.warnings = list(audit.warnings or []) + dedup_warnings

        # Derivative guard (final safety net): drop any item that still reproduces
        # published instrument text after all revision passes. Runs last so the
        # meta-editor cannot re-introduce near-copies after the early regeneration.
        if settings.DERIVATIVE_GUARD_ENABLED and settings.APP_MODE != "mock":
            try:
                from backend.agents.derivative_guard import find_derivative_items, load_published_library
                _lib = load_published_library()
                if _lib:
                    _flagged = find_derivative_items(deduped_items, _lib, settings.DERIVATIVE_GUARD_THRESHOLD)
                    if _flagged:
                        _drop_idx = {i for (i, *_rest) in _flagged}
                        logger.warning(
                            "FINALIZE_DERIVATIVE_GUARD dropping %d near-copy item(s): %s",
                            len(_flagged),
                            [(deduped_items[i].item_text, m, round(r, 3)) for (i, m, _inst, r) in _flagged],
                        )
                        deduped_items = [it for j, it in enumerate(deduped_items) if j not in _drop_idx]
                        audit.warnings = list(audit.warnings or []) + [
                            f"derivative_guard: dropped {len(_flagged)} item(s) that reproduced published instrument text"
                        ]
                        _floor = int(getattr(user_request, "min_items_per_facet", 3) or 3)
                        _counts: dict = {}
                        for _it in deduped_items:
                            _key = facet_key(_it.facet_name)
                            _counts[_key] = _counts.get(_key, 0) + 1
                        _facets = [f.facet_name for f in getattr(state.get("facet_mapping"), "facets", None) or []]
                        for _name in _facets if len(_facets) > 1 else []:
                            _have = _counts.get(facet_key(_name), 0)
                            if _have < _floor:
                                _msg = f"facet '{_name}' has {_have} item(s) after the final copy check (floor {_floor})"
                                logger.warning("FINALIZE_DERIVATIVE_FLOOR: %s", _msg)
                                audit.warnings = list(audit.warnings or []) + [_msg]
            except Exception as e:  # noqa: BLE001 — guard must never break finalization
                logger.warning("FINALIZE_DERIVATIVE_GUARD failed: %s", e)

        from backend.agents.item_writer import _is_multi_facet, facet_quota_for
        _floor = int(getattr(user_request, "min_items_per_facet", 3) or 3)
        _mapping = state.get("facet_mapping")
        _multi = _mapping is not None and _is_multi_facet(_mapping)
        _counts = facet_quota_for(deduped_items, _mapping) if _multi else {}
        _warned = " ".join(audit.warnings or [])
        _short = [
            f"facet '{n}' has {_counts.get(n, 0)} item(s) in the final set (floor {_floor})"
            for n in ([f.facet_name for f in _mapping.facets] if _multi else [])
            if _counts.get(n, 0) < _floor and f"facet '{n}' has" not in _warned
        ]
        if len(deduped_items) < user_request.item_count:
            _short.append(f"final set has {len(deduped_items)} item(s) for {user_request.item_count} requested")
        for _msg in _short:
            logger.warning("FINALIZE_SHORT_SCALE: %s", _msg)
        audit.warnings = list(audit.warnings or []) + _short

        if pfa_result_for_output is not None and (
            [ld.item_text for ld in pfa_result_for_output.loadings] != [it.item_text for it in deduped_items]
        ):
            try:
                if _remaining_seconds(state) < 30:
                    raise TimeoutError(f"{_remaining_seconds(state):.0f}s left")
                from backend.agents.pfa_estimator import run_pfa
                pfa_result_for_output = run_pfa(
                    deduped_items,
                    facet_mapping=state.get("facet_mapping"),
                    items_dropped=state.get("pfa_dropped_indices", []),
                )
                logger.warning(
                    "FINALIZE_PFA_RESCORE final items=%d recovery=%s",
                    len(deduped_items), pfa_result_for_output.factor_recovery_rate,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("FINALIZE_PFA_RESCORE failed: %s", e)
                pfa_result_for_output = None
                audit.warnings = list(audit.warnings or []) + [
                    f"pfa: recovery not re-scored on the final items ({e}), so no recovery is reported"
                ]

        out = FinalOutput(
            final_items=deduped_items,
            audit=audit,
            user_request=user_request,
            linguistic_feedback=linguistic_feedback,
            bias_feedback=bias_feedback,
            content_feedback=content_feedback,
            iteration_history=iteration_history,
            persona_validation=state.get("persona_validation"),
            expert_consensus=state.get("expert_consensus"),
            pfa_result=pfa_result_for_output,
        )

        # Phase 10: Extract GPT-5.2 analytics toggle
        gpt52_enabled = user_request.use_gpt52_analytics if user_request and hasattr(user_request, "use_gpt52_analytics") else False

        return {"final_output": out, "pfa_pruning_result": pfa_result_for_output, "gpt52_analytics_enabled": gpt52_enabled}


async def correlation_node(state: GraphState) -> GraphState:
    """Correlation analysis using embedding cosine similarity and McDonald's omega.

    Uses Hommel & Arslan (2024) methodology: sentence-embedding cosine similarity
    to estimate pairwise correlations, then calculates McDonald's omega.
    """
    with step("correlation_node", state):
        logger.info("ELAPSED %.0fs at correlation_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        try:
            # Extract finalized items from state
            final_output = state.get("final_output")
            if not final_output:
                logger.warning("No final_output in state, skipping correlation analysis")
                return {}

            final_items = final_output.final_items
            if len(final_items) < 3:
                logger.info(f"Too few items ({len(final_items)}) for correlation analysis (minimum 3), skipping")
                return {}

            # Extract item texts and construct name
            item_texts = [item.item_text for item in final_items]
            user_request = state.get("user_request")
            construct_name = user_request.construct_name if user_request else "Unknown Construct"

            logger.info(f"Starting correlation analysis for {len(item_texts)} items measuring '{construct_name}'")

            # Import correlation modules
            from backend.agents.correlation_estimator import estimate_pairwise_correlations
            from backend.analytics.omega_calculator import calculate_pseudo_alpha
            from backend.schemas import CorrelationMatrix

            # Estimate pairwise correlations using embedding cosine similarity
            cells = await estimate_pairwise_correlations(item_texts, construct_name)

            if not cells:
                logger.warning("Correlation estimation returned no cells, skipping pseudo-alpha calculation")
                return {}

            # Pseudo-alpha (standardized alpha on the semantic matrix)
            alpha_result = calculate_pseudo_alpha(cells, num_items=len(item_texts))
            pseudo_alpha = alpha_result["pseudo_alpha"]
            internal_consistency_flag = alpha_result["internal_consistency_flag"]

            # Build CorrelationMatrix — a failed calculation stays None so the
            # UI can say "not estimable" instead of showing a fabricated 0.000
            from backend.agents.correlation_estimator import active_embedding_model as _active_embedding_model

            _corr_embedding_model = _active_embedding_model()
            correlation_matrix = CorrelationMatrix(
                cells=cells,
                pseudo_alpha=pseudo_alpha,
                mean_inter_item_correlation=alpha_result["mean_inter_item_correlation"],
                internal_consistency_flag=internal_consistency_flag,
                guidance=alpha_result.get("guidance"),
                embedding_model=_corr_embedding_model,
            )

            # Update FinalOutput with correlation_matrix
            updated_final_output = final_output.model_copy(deep=True)
            updated_final_output.correlation_matrix = correlation_matrix

            logger.info(
                "Correlation analysis complete: pseudo_alpha=%s, mean_r=%.3f, flag=%s",
                f"{pseudo_alpha:.3f}" if pseudo_alpha is not None else "not_estimable",
                alpha_result["mean_inter_item_correlation"],
                internal_consistency_flag,
            )

            # TODO: Track GPT-5.2 token usage from correlation estimation
            # For now, return updated FinalOutput
            return {"final_output": updated_final_output}

        except EmbeddingsUnavailable as e:
            logger.warning("Correlation analysis skipped: %s", e)
            return {}
        except Exception as e:
            logger.error(f"Correlation analysis failed: {e}", exc_info=True)
            # Graceful failure: return empty dict, FinalOutput.correlation_matrix stays None
            return {}


def comparison_node(state: GraphState) -> GraphState:
    """Instrument comparison: search for convergent/discriminant instruments and detect plagiarism.

    Phase 9 Plan 02: Real implementation - discovers comparison instruments via Perplexity search,
    scores convergent validity, runs plagiarism detection, and updates FinalOutput.
    """
    with step("comparison_node", state):
        logger.info("ELAPSED %.0fs at comparison_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        _comparison_phase_start = _time.time()
        logger.info("COMPARISON_PHASE start")
        try:
            # Extract finalized items from state
            final_output = state.get("final_output")
            if not final_output:
                logger.warning("No final_output in state, skipping comparison analysis")
                return {}

            final_items = final_output.final_items
            if not final_items:
                logger.warning("No final items in final_output, skipping comparison analysis")
                return {}

            # Extract user request for construct info
            user_request = state.get("user_request")
            if not user_request:
                logger.warning("No user_request in state, skipping comparison analysis")
                return {}

            construct_name = user_request.construct_name
            construct_definition = user_request.construct_definition

            logger.info(f"Starting instrument comparison for '{construct_name}'")

            # Import search and scoring modules
            from backend.agents.instrument_searcher import search_instruments
            from backend.agents.validity_scorer import score_convergent_validity
            from backend.analytics.similarity_calculator import get_plagiarism_detector

            # Search for convergent and discriminant instruments
            _t_search = _time.time()
            convergent_instrument, discriminant_instrument = search_instruments(
                construct_name, construct_definition
            )
            logger.info(
                "COMPARISON_SEARCH_INSTRUMENTS elapsed=%.2fs convergent=%s discriminant=%s",
                _time.time() - _t_search,
                convergent_instrument.name, discriminant_instrument.name,
            )

            logger.info(
                f"Found comparison instruments: convergent={convergent_instrument.name}, "
                f"discriminant={discriminant_instrument.name}"
            )

            # Extract item texts for validity scoring
            item_texts = [item.item_text for item in final_items]

            # Score convergent validity (embedding-based when items available, LLM fallback)
            _t_validity = _time.time()
            gpt52_enabled = bool(getattr(user_request, "use_gpt52_analytics", False))
            convergent_score, convergent_method = score_convergent_validity(
                item_texts,
                convergent_instrument.name,
                convergent_instrument.measured_construct,
                construct_name,
                published_items=convergent_instrument.items,
                gpt52_enabled=gpt52_enabled,
            )
            logger.info(
                "COMPARISON_CONVERGENT_VALIDITY elapsed=%.2fs method=%s score=%s",
                _time.time() - _t_validity, convergent_method,
                f"{convergent_score:.3f}" if convergent_score is not None else "not_estimable",
            )
            convergent_instrument = convergent_instrument.model_copy(
                update={"validity_method": convergent_method}
            )

            # 1B: Convergent validity ceiling warning
            if convergent_score is not None and convergent_score > 0.85:
                ceiling_warning = (
                    f"Convergent validity of {convergent_score:.2f} with {convergent_instrument.name} "
                    f"suggests items may be derivative (expected: 0.60-0.80)"
                )
                logger.warning(f"CONVERGENT_CEILING_WARNING {ceiling_warning}")
                # Will be added to plagiarism_flags below with key -1

            # Run plagiarism detection against known instrument items
            from data.known_instrument_items import lookup_instrument_items
            published_items = lookup_instrument_items(convergent_instrument.name)
            if not published_items:
                # Try construct name as fallback
                published_items = lookup_instrument_items(construct_name)
            logger.info(f"Plagiarism check: {len(published_items)} known items for '{convergent_instrument.name}'")

            _t_plag = _time.time()
            plagiarism_warning = None
            try:
                plagiarism_detector = get_plagiarism_detector()
                plagiarism_flags = plagiarism_detector.detect_plagiarism(
                    item_texts,
                    published_items,
                    convergent_instrument.name
                )
                logger.info(
                    "COMPARISON_PLAGIARISM_CHECK elapsed=%.2fs known_items=%d flags=%d",
                    _time.time() - _t_plag, len(published_items), len(plagiarism_flags),
                )
            except Exception as plag_error:
                # An optional overlap check must never discard the instruments
                # and validity scores already computed above.
                plagiarism_flags = {}
                # Member-visible: never interpolate the provider exception (it can
                # carry a masked key fragment and internal URLs). Detail stays in logs.
                plagiarism_warning = "Plagiarism check unavailable for this run."
                logger.warning(
                    "COMPARISON_PLAGIARISM_CHECK failed after %.2fs: %s",
                    _time.time() - _t_plag, plag_error,
                )

            # Add convergent ceiling warning to plagiarism flags
            if convergent_score is not None and convergent_score > 0.85:
                plagiarism_flags[-1] = (
                    f"Convergent validity of {convergent_score:.2f} with {convergent_instrument.name} "
                    f"suggests items may be derivative (expected: 0.60-0.80)"
                )

            # Update FinalOutput with comparison data
            updated_final_output = final_output.model_copy(deep=True)
            updated_final_output.comparison_instruments = [convergent_instrument, discriminant_instrument]
            updated_final_output.plagiarism_flags = plagiarism_flags if plagiarism_flags else None
            updated_final_output.convergent_validity_score = convergent_score
            if plagiarism_warning:
                updated_final_output.audit.warnings = (
                    list(updated_final_output.audit.warnings or []) + [plagiarism_warning]
                )

            logger.info(
                f"Comparison analysis complete: {len(updated_final_output.comparison_instruments)} instruments, "
                f"{len(plagiarism_flags)} plagiarism flags"
            )
            logger.info(
                "COMPARISON_PHASE done elapsed=%.2fs status=success",
                _time.time() - _comparison_phase_start,
            )

            return {"final_output": updated_final_output}

        except Exception as e:
            logger.error(f"Comparison analysis failed: {e}", exc_info=True)
            logger.info(
                "COMPARISON_PHASE done elapsed=%.2fs status=failed error_type=%s",
                _time.time() - _comparison_phase_start, type(e).__name__,
            )
            # Graceful failure: return empty dict, comparison fields stay default
            return {}


def cross_construct_node(state: GraphState) -> GraphState:
    """Cross-construct discriminant validity analysis.

    Phase 9 Plan 02: Real implementation - scores discriminant validity between target construct
    and comparison constructs, builds CrossConstructComparison with validity flags.
    """
    with step("cross_construct_node", state):
        logger.info("ELAPSED %.0fs at cross_construct_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        try:
            # Extract finalized items from state
            final_output = state.get("final_output")
            if not final_output:
                logger.warning("No final_output in state, skipping cross-construct analysis")
                return {}

            # Check if comparison instruments were found
            if not final_output.comparison_instruments:
                logger.warning("No comparison_instruments in final_output, skipping cross-construct analysis")
                return {}

            if len(final_output.comparison_instruments) < 2:
                logger.warning(
                    "Only %d comparison instrument(s) found, need 2 for cross-construct analysis",
                    len(final_output.comparison_instruments),
                )
                return {}

            final_items = final_output.final_items
            if not final_items:
                logger.warning("No final items in final_output, skipping cross-construct analysis")
                return {}

            # Extract user request for construct info
            user_request = state.get("user_request")
            if not user_request:
                logger.warning("No user_request in state, skipping cross-construct analysis")
                return {}

            construct_name = user_request.construct_name

            logger.info(f"Starting cross-construct analysis for '{construct_name}'")

            # Import scoring module
            from backend.agents.validity_scorer import score_discriminant_validity
            from backend.schemas import CrossConstructComparison

            # Get discriminant instrument (second one from comparison_instruments)
            discriminant_instrument = final_output.comparison_instruments[1]

            # 1C: If construct_exclusions set, use it as discriminant construct
            exclusion_construct = None
            if user_request.construct_exclusions:
                exclusion_construct = user_request.construct_exclusions
                logger.info(f"Using construct_exclusions as discriminant target: '{exclusion_construct}'")

            # Extract item texts
            item_texts = [item.item_text for item in final_items]

            # Score discriminant validity (embedding-based when items available, LLM fallback)
            disc_name = discriminant_instrument.name
            disc_construct = exclusion_construct or discriminant_instrument.measured_construct
            discriminant_pair, disc_method = score_discriminant_validity(
                item_texts,
                disc_name,
                disc_construct,
                construct_name,
                published_items=discriminant_instrument.items,
                gpt52_enabled=bool(getattr(user_request, "use_gpt52_analytics", False)),
            )

            corr = discriminant_pair.estimated_correlation
            flag = discriminant_pair.discriminant_validity_flag
            logger.info(
                "Discriminant validity: correlation=%s, flag=%s (method=%s)",
                f"{corr:.2f}" if corr is not None else "not_estimable",
                flag, disc_method,
            )

            # Build analysis summary
            if corr is None:
                summary = (
                    f"Discriminant validity between '{construct_name}' and "
                    f"'{discriminant_instrument.measured_construct}' could not be estimated "
                    f"({'scoring disabled' if disc_method == 'disabled' else 'scoring failed'})."
                )
            elif flag == "concern":
                summary = (
                    f"High overlap detected between '{construct_name}' and '{discriminant_instrument.measured_construct}' "
                    f"(estimated r = {corr:.2f}). Consider refining item wording to improve discriminant validity."
                )
            else:
                summary = (
                    f"Adequate discriminant validity between '{construct_name}' and '{discriminant_instrument.measured_construct}' "
                    f"(estimated r = {corr:.2f}). Constructs appear sufficiently distinct."
                )

            # Build CrossConstructComparison
            if disc_method == "embedding":
                disc_disclaimer = "Embedding-based cosine similarity (Hommel & Arslan, 2024)"
            elif corr is None:
                disc_disclaimer = "Not estimable — no fabricated value substituted"
            else:
                disc_disclaimer = "LLM-estimated (no published items available), not empirically validated"
            cross_construct_analysis = CrossConstructComparison(
                target_construct=construct_name,
                comparison_constructs=[discriminant_instrument.measured_construct],
                analysis_summary=summary,
                construct_pairs=[discriminant_pair],
                disclaimer=disc_disclaimer,
            )

            # Update FinalOutput
            updated_final_output = final_output.model_copy(deep=True)
            updated_final_output.cross_construct_analysis = cross_construct_analysis

            logger.info("Cross-construct analysis complete")

            return {"final_output": updated_final_output}

        except Exception as e:
            logger.error(f"Cross-construct analysis failed: {e}", exc_info=True)
            # Graceful failure: return empty dict, cross_construct_analysis stays None
            return {}


def _run_pfa_analytics_safe(state: GraphState) -> dict:
    """Synchronous PFA analytics for use inside asyncio.to_thread.

    Returns a dict with key 'pfa_result' on success, empty dict on failure or
    when prerequisites are missing. Designed to run in parallel with the slower
    comparison_node so PFA never gets time-starved.
    """
    if not settings.PFA_ENABLED:
        return {}
    final_output = state.get("final_output")
    if not final_output or len(final_output.final_items) < 3:
        return {}
    try:
        from backend.analytics.pfa_analytics import compute_pfa_analytics
        pfa_result = compute_pfa_analytics(
            final_items=final_output.final_items,
            facet_mapping=state.get("facet_mapping"),
            items_dropped=state.get("pfa_dropped_indices", []),
        )
        logger.info(
            "PFA_ANALYTICS done (parallel) verdict=%s recovery=%s rmsr=%s",
            pfa_result.fit_verdict,
            pfa_result.factor_recovery_rate,
            pfa_result.rmsr,
        )
        return {"pfa_result": pfa_result}
    except Exception as e:
        logger.error(f"PFA analytics (parallel) failed: {e}", exc_info=True)
        return {}


def _run_synthetic_pilot_safe(state: GraphState) -> dict:
    """Synchronous synthetic-respondent pilot for use inside asyncio.to_thread.

    Returns {'synthetic_pilot': SyntheticPilotResult} on success, empty dict
    when disabled, time-starved, or failed. Never raises."""
    if not settings.SYNTHETIC_PILOT_ENABLED:
        return {}
    final_output = state.get("final_output")
    if not final_output or len(final_output.final_items) < 2:
        return {}
    remaining = _remaining_seconds(state)
    if remaining < settings.SYNTHETIC_PILOT_MIN_REMAINING_SECS:
        logger.warning(
            "SYNTHETIC_PILOT_BUDGET remaining=%.0fs (<%ds) — skipping",
            remaining, settings.SYNTHETIC_PILOT_MIN_REMAINING_SECS,
        )
        return {}
    try:
        from backend.agents.synthetic_respondents import run_synthetic_pilot

        facet_mapping = state.get("facet_mapping")
        facet_names = (
            [f.facet_name for f in facet_mapping.facets] if facet_mapping else []
        )
        result, usage = run_synthetic_pilot(
            state["user_request"],
            final_output.final_items,
            facet_names,
            n_respondents=settings.SYNTHETIC_N_RESPONDENTS,
        )
        if result is None:
            return {}
        logger.info(
            "SYNTHETIC_PILOT tokens input=%d output=%d",
            usage.input_tokens, usage.output_tokens,
        )
        return {"synthetic_pilot": result}
    except Exception as e:
        logger.error(f"Synthetic pilot failed: {e}", exc_info=True)
        return {}


def _run_ega_semantic_safe(state: GraphState) -> dict:
    """Semantic-threshold EGA network on the final items' embeddings.

    Returns {'ega_semantic': EGAResult} or empty dict on failure/too few
    items. Heuristic signal — labeled as such in the schema disclaimer."""
    final_output = state.get("final_output")
    if not final_output or len(final_output.final_items) < 4:
        return {}
    try:
        import numpy as np

        from backend.agents.correlation_estimator import (
            compute_cosine_similarity_matrix,
            embed_items_sync,
        )
        from backend.analytics.ega import build_ega_result, build_semantic_network

        items = final_output.final_items
        embeddings = embed_items_sync(
            [it.item_text for it in items], model=settings.EMBEDDING_MODEL
        )
        # Unsigned embeddings: the network keeps only positive edges, so
        # sign-flipping reverse-keyed items would cut them off from their
        # same-topic siblings and report them as a separate dimension.
        sim = compute_cosine_similarity_matrix(embeddings)
        network = build_semantic_network(sim)
        result = build_ega_result(network, "semantic_threshold")
        logger.info(
            "EGA_SEMANTIC done n_dimensions=%d redundant_pairs=%d",
            result.n_dimensions, len(result.redundant_pairs),
        )
        return {"ega_semantic": result}
    except EmbeddingsUnavailable as e:
        logger.warning("Semantic EGA skipped: %s", e)
        return {}
    except Exception as e:
        logger.error(f"Semantic EGA failed: {e}", exc_info=True)
        return {}


def _run_qualitative_safe(state: GraphState) -> dict:
    """Synchronous qualitative-question generation for asyncio.to_thread.

    Returns {'qualitative_questions': [...], 'qualitative_warnings': [...]}
    on success, empty dict when the toggle is off or generation failed."""
    user_request = state.get("user_request")
    if not user_request or not getattr(user_request, "include_qualitative", False):
        return {}
    try:
        from backend.agents.qualitative_generator import generate_qualitative_questions

        questions, warnings, usage = generate_qualitative_questions(
            user_request,
            state.get("facet_mapping"),
            state.get("evidence") or [],
        )
        logger.info(
            "QUALITATIVE tokens input=%d output=%d",
            usage.input_tokens, usage.output_tokens,
        )
        return {"qualitative_questions": questions, "qualitative_warnings": warnings}
    except Exception as e:
        logger.error(f"Qualitative generation failed: {e}", exc_info=True)
        return {}


async def analytics_dispatch_node(state: GraphState) -> GraphState:
    """Run analytics in parallel using asyncio.gather, then merge results.

    Correlation, comparison, AND Pseudo-Factor Analysis run concurrently in
    Phase 1. Cross-construct runs after comparison completes because it
    depends on comparison_instruments.

    PFA is in the parallel batch (not sequential after comparison) because
    correlation+comparison can take 30-40s, and running PFA after them
    starves it of time. Since PFA only takes ~1-2s, it completes alongside
    the slower comparison_node and is essentially free time-wise.
    """
    with step("analytics_dispatch_node", state):
        logger.info("ELAPSED %.0fs at analytics_dispatch_node", _VERCEL_MAX_DURATION - _remaining_seconds(state))
        final_output = state.get("final_output")
        if not final_output or len(final_output.final_items) < 3:
            logger.info(f"Too few items for analytics (minimum 3), skipping")
            return {}

        gpt52_enabled = state.get("gpt52_analytics_enabled", False)
        remaining = _remaining_seconds(state)
        logger.info(
            "Running parallel analytics (GPT-5.2 enabled: %s, remaining: %.0fs)",
            gpt52_enabled, remaining,
        )

        updated = final_output.model_copy(deep=True)

        # Phase 1: correlation + comparison + PFA in parallel.
        # PFA runs in this batch because it's fast (~1-2s) and would otherwise
        # be time-starved by the slower comparison_node (30-40s).
        # Hard wall-clock ceiling: a stalled lane must never push the run past
        # the Vercel 300s kill (which would discard the whole response).
        # Cancellation stops the wait, not the to_thread workers — acceptable,
        # the function returns and the instance freezes/recycles.
        gather_timeout = max(5.0, _remaining_seconds(state) - 30.0)
        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    correlation_node(state),
                    asyncio.to_thread(comparison_node, state),
                    asyncio.to_thread(_run_pfa_analytics_safe, state),
                    asyncio.to_thread(_run_synthetic_pilot_safe, state),
                    asyncio.to_thread(_run_qualitative_safe, state),
                    asyncio.to_thread(_run_ega_semantic_safe, state),
                    return_exceptions=True,
                ),
                timeout=gather_timeout,
            )
        except asyncio.TimeoutError:
            logger.error(
                "ANALYTICS_TIMEOUT gather exceeded %.0fs budget — returning without analytics "
                "(items and audit from finalize are preserved)",
                gather_timeout,
            )
            return {}

        correlation_result, comparison_result, pfa_result_dict, synthetic_result, qualitative_result, ega_result = results
        logger.info(
            "ANALYTICS_RESULTS correlation=%s comparison=%s pfa=%s synthetic=%s qualitative=%s ega=%s",
            "ok" if isinstance(correlation_result, dict) else type(correlation_result).__name__,
            "ok" if isinstance(comparison_result, dict) else type(comparison_result).__name__,
            "ok" if isinstance(pfa_result_dict, dict) and pfa_result_dict.get("pfa_result") else "missing",
            "ok" if isinstance(synthetic_result, dict) and synthetic_result.get("synthetic_pilot") else "off",
            "ok" if isinstance(qualitative_result, dict) and qualitative_result.get("qualitative_questions") else "off",
            "ok" if isinstance(ega_result, dict) and ega_result.get("ega_semantic") else "off",
        )

        if isinstance(correlation_result, dict) and "final_output" in correlation_result:
            updated.correlation_matrix = correlation_result["final_output"].correlation_matrix
            # 1D: Pairwise redundancy detection
            if updated.correlation_matrix and updated.correlation_matrix.cells:
                redundancy_flags = []
                for cell in updated.correlation_matrix.cells:
                    if cell.correlation > 0.75:
                        redundancy_flags.append(
                            f"Items {cell.item_i_index + 1} and {cell.item_j_index + 1} are redundant "
                            f"(r = {cell.correlation:.2f}) — consider replacing one"
                        )
                if redundancy_flags:
                    updated.correlation_matrix.redundancy_flags = redundancy_flags
                    logger.warning(f"REDUNDANCY_FLAGS count={len(redundancy_flags)}")
        elif isinstance(correlation_result, Exception):
            logger.error(f"Correlation analysis failed: {correlation_result}")

        if isinstance(comparison_result, dict) and "final_output" in comparison_result:
            comp_fo = comparison_result["final_output"]
            updated.comparison_instruments = comp_fo.comparison_instruments
            updated.plagiarism_flags = comp_fo.plagiarism_flags
            updated.convergent_validity_score = comp_fo.convergent_validity_score
            # comparison_node records e.g. "Plagiarism check unavailable" on its
            # own copy of the audit; carry any new warnings across.
            for w in comp_fo.audit.warnings or []:
                if w not in (updated.audit.warnings or []):
                    updated.audit.warnings = list(updated.audit.warnings or []) + [w]
        elif isinstance(comparison_result, Exception):
            logger.error(f"Comparison analysis failed: {comparison_result}")

        # Apply PFA result from the parallel run
        if isinstance(pfa_result_dict, dict) and pfa_result_dict.get("pfa_result"):
            updated.pfa_result = pfa_result_dict["pfa_result"]
        elif isinstance(pfa_result_dict, Exception):
            logger.error(f"PFA analytics (parallel) raised: {pfa_result_dict}")

        # Fallback chain: if PFA still missing, use pruning result
        if not updated.pfa_result and state.get("pfa_pruning_result"):
            logger.info("PFA_ANALYTICS using pruning_result as fallback")
            updated.pfa_result = state.get("pfa_pruning_result")

        if isinstance(synthetic_result, dict) and synthetic_result.get("synthetic_pilot"):
            updated.synthetic_pilot = synthetic_result["synthetic_pilot"]
        elif isinstance(synthetic_result, Exception):
            logger.error(f"Synthetic pilot raised: {synthetic_result}")

        if isinstance(qualitative_result, dict) and qualitative_result.get("qualitative_questions"):
            updated.qualitative_questions = qualitative_result["qualitative_questions"]
        elif isinstance(qualitative_result, Exception):
            logger.error(f"Qualitative generation raised: {qualitative_result}")
        if isinstance(qualitative_result, dict) and qualitative_result.get("qualitative_warnings"):
            existing_warnings = list(updated.audit.warnings or [])
            updated.audit.warnings = existing_warnings + qualitative_result["qualitative_warnings"]

        if isinstance(ega_result, dict) and ega_result.get("ega_semantic"):
            updated.ega_semantic = ega_result["ega_semantic"]
        elif isinstance(ega_result, Exception):
            logger.error(f"Semantic EGA raised: {ega_result}")

        # Statistical EGA runs on the synthetic pilot's Pearson matrix — only
        # meaningful where a real N exists, so it waits for the pilot result.
        # A degenerate (zero-variance) item leaves gaps in the cell list; a
        # gap imputed as 0.0 would present a missing-data artifact as a real
        # dimension, so an incomplete cell set skips the network entirely.
        pilot = updated.synthetic_pilot
        expected_cells = pilot.n_items * (pilot.n_items - 1) // 2 if pilot else 0
        if pilot and pilot.cells and len(pilot.cells) != expected_cells:
            logger.warning(
                "EGA_SYNTHETIC skipped: incomplete correlation cells (%d/%d — degenerate item)",
                len(pilot.cells), expected_cells,
            )
        elif (
            pilot and pilot.cells
            and _remaining_seconds(state) > 15
        ):
            try:
                import numpy as np

                from backend.analytics.ega import build_ebic_glasso_network, build_ega_result

                pearson = np.eye(pilot.n_items)
                for cell in pilot.cells:
                    pearson[cell.item_i_index, cell.item_j_index] = cell.correlation
                    pearson[cell.item_j_index, cell.item_i_index] = cell.correlation
                # Graphical lasso is CPU-bound; keep it off the event loop so
                # the other run's SSE stream and /status stay responsive.
                network = await asyncio.to_thread(
                    build_ebic_glasso_network, pearson, pilot.n_respondents
                )
                if network is not None:
                    updated.ega_synthetic = build_ega_result(network, "ebic_glasso_synthetic")
                    logger.info(
                        "EGA_SYNTHETIC done n_dimensions=%d",
                        updated.ega_synthetic.n_dimensions,
                    )
            except Exception as e:
                logger.error(f"Synthetic EGA failed: {e}", exc_info=True)

        # Phase 2: cross-construct (needs comparison_instruments from phase 1)
        # Time-budget check: cross-construct requires 2 GPT-5.2 calls (~30-60s).
        # Skip if insufficient time to prevent hard Vercel timeout.
        remaining = _remaining_seconds(state)
        if not updated.comparison_instruments:
            logger.info("No comparison instruments found, skipping cross-construct analysis")
        elif remaining < 40:
            logger.warning(
                "CROSS_CONSTRUCT_BUDGET remaining=%.0fs (<40s) — skipping to prevent Vercel timeout",
                remaining,
            )
        else:
            cross_state = dict(state)
            cross_state["final_output"] = updated
            try:
                cross_result = await asyncio.to_thread(cross_construct_node, cross_state)
                if isinstance(cross_result, dict) and "final_output" in cross_result:
                    updated.cross_construct_analysis = cross_result["final_output"].cross_construct_analysis
            except Exception as e:
                logger.error(f"Cross-construct analysis failed: {e}")

        return {"final_output": updated}


def build_graph(checkpointer=None):
    """Build and compile the LangGraph workflow."""
    builder = StateGraph(GraphState)

    builder.add_node("init_run", init_run)
    builder.add_node("retrieve_node", retrieve_node)
    builder.add_node("item_writer_node", item_writer_node)
    builder.add_node("validation_node", validation_node)
    builder.add_node("regenerate_items_node", regenerate_items_node)
    # Reviewers run in parallel inside reviewers_fanout_node; the analytics
    # functions (correlation/comparison/cross-construct) are called directly
    # by analytics_dispatch_node — neither group is registered as graph nodes.
    builder.add_node("reviewers_fanout_node", reviewers_fanout_node)
    builder.add_node("critic_node", critic_node)
    builder.add_node("meta_editor_node", meta_editor_node)
    builder.add_node("finalize_node", finalize_node)
    builder.add_node("analytics_dispatch_node", analytics_dispatch_node)

    builder.add_node("facet_mapper_node", facet_mapper_node)
    # Phase 14-15: PFA pruning + expert panel + expert revision
    builder.add_node("pfa_pruning_node", pfa_pruning_node)
    builder.add_node("expert_panel_node", expert_panel_node)
    builder.add_node("expert_revision_node", expert_revision_node)

    builder.add_edge(START, "init_run")
    builder.add_edge("init_run", "retrieve_node")
    builder.add_edge("retrieve_node", "facet_mapper_node")
    builder.add_edge("facet_mapper_node", "item_writer_node")

    # Validation gate BEFORE reviewers
    # validation_node returns Command object for conditional routing
    builder.add_edge("item_writer_node", "validation_node")

    # Regeneration loops back to validation
    builder.add_edge("regenerate_items_node", "validation_node")

    # Use parallel reviewers instead of sequential
    builder.add_edge("reviewers_fanout_node", "critic_node")

    # Critic routes to either meta-editor (revise) or PFA pruning (accept).
    # Meta-editor loops back into parallel reviewers.
    builder.add_edge("meta_editor_node", "reviewers_fanout_node")

    # Phase 14-15: PFA pruning → expert panel → one final meta-editor pass → finalize.
    builder.add_edge("pfa_pruning_node", "expert_panel_node")
    builder.add_edge("expert_panel_node", "expert_revision_node")
    builder.add_edge("expert_revision_node", "finalize_node")

    # Phase 10: Analytics dispatch (correlation + comparison parallel, then cross-construct, then PFA)
    builder.add_edge("finalize_node", "analytics_dispatch_node")
    builder.add_edge("analytics_dispatch_node", END)

    return builder.compile(checkpointer=checkpointer)
