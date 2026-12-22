from __future__ import annotations

import logging
import re
import time
import unicodedata
import uuid
from typing import Dict, List, Tuple

from backend.agents.facet_utils import facet_key, is_multi_facet
from backend.agents.llm_utils import add_usage, invoke_structured_with_usage, TokenUsage
from backend.agents.prompt_loader import load_prompt
from backend.schemas import DraftItem, EvidenceChunk, FacetMapperResponse, ItemWriterResponse, UserRequest
from backend.settings import settings

logger = logging.getLogger("lmaig.item_writer")
TOP_UP_ROUNDS = 2
MIN_SECONDS_FOR_A_CALL = 60
REVERSE_KEYING = re.compile(r"\brevers|\bnegative(?:ly)?[\s-]+(?:word|key|scor|cod|phras)")
REFUSAL = re.compile(r"\b(?:no|not|don.?t|never|avoid|without|exclude|remove|fewer|less)\b")


def facet_quota_for(items: List[DraftItem], facet_mapping: FacetMapperResponse | None) -> Dict[str, int]:
    """Count items per mapped facet, keyed by the mapping's own facet names."""
    if not is_multi_facet(facet_mapping):
        return {}
    names = {facet_key(f.facet_name): f.facet_name for f in facet_mapping.facets}
    quota: Dict[str, int] = {}
    for item in items:
        name = names.get(facet_key(item.facet_name))
        if name:
            quota[name] = quota.get(name, 0) + 1
    return quota


def balanced_quota(facet_mapping: FacetMapperResponse, item_count: int, floor: int = 1) -> Dict[str, int]:
    """Mapper targets raised to the floor, then adjusted one item at a time until they sum to item_count."""
    quota = {f.facet_name: max(f.target_item_count, floor) for f in facet_mapping.facets}
    names = list(quota)
    while sum(quota.values()) < item_count:
        quota[min(names, key=quota.get)] += 1
    while sum(quota.values()) > item_count and max(quota.values()) > floor:
        quota[max(names, key=quota.get)] -= 1
    return quota


def regeneration_quota(replaced: List[DraftItem], facet_mapping: FacetMapperResponse | None) -> Dict[str, int] | None:
    """Facets of the replaced items, with any unmatched ones spread over the smallest facets."""
    if not is_multi_facet(facet_mapping):
        return None
    quota = {f.facet_name: 0 for f in facet_mapping.facets}
    quota.update(facet_quota_for(replaced, facet_mapping))
    for _ in range(len(replaced) - sum(quota.values())):
        quota[min(quota, key=quota.get)] += 1
    return {name: n for name, n in quota.items() if n > 0}


def _canonical_facet_names(items: List[DraftItem], facet_mapping: FacetMapperResponse) -> None:
    names = {facet_key(f.facet_name): f.facet_name for f in facet_mapping.facets}
    for item in items:
        name = names.get(facet_key(item.facet_name))
        if name:
            item.facet_name = name


def _restrict_mapping(facet_mapping: FacetMapperResponse, quota: Dict[str, int]) -> FacetMapperResponse:
    facets = [
        f.model_copy(update={"target_item_count": quota[f.facet_name]})
        for f in facet_mapping.facets
        if quota.get(f.facet_name, 0) > 0
    ]
    return facet_mapping.model_copy(update={"facets": facets})


def assign_by_facet(old_items: List[DraftItem], new_items: List[DraftItem]) -> List[DraftItem]:
    """Pair each replaced item with a new item of the same facet first, then any unused one, else keep it."""
    unused = list(new_items)
    out: List[DraftItem | None] = [None] * len(old_items)
    for i, old in enumerate(old_items):
        match = next((n for n in unused if facet_key(n.facet_name) == facet_key(old.facet_name)), None)
        if match is not None:
            unused.remove(match)
            out[i] = match
    for i, old in enumerate(old_items):
        if out[i] is None:
            out[i] = unused.pop(0) if unused else old
            if out[i] is not old:
                logger.warning("ITEM_WRITER_FACET_SWAP slot=%s now=%s", old.facet_name, out[i].facet_name)
    return out


def other_items_note(items: List[DraftItem], replaced: List[int]) -> str:
    others = [it.item_text for i, it in enumerate(items) if i not in set(replaced)]
    if not others:
        return ""
    return "These items stay in the scale. Do not repeat or closely paraphrase any of them:\n" + "\n".join(f"- {t}" for t in others)


def merge_replacements(items: List[DraftItem], indices: List[int], new_items: List[DraftItem], source: str = "writer") -> List[DraftItem]:
    """Put each new item in its slot unless it repeats another item of the scale, in which case the old item stays."""
    merged = list(items)
    for idx, new_item in zip(indices, new_items):
        taken = {duplicate_key(it.item_text) for j, it in enumerate(merged) if j != idx}
        if duplicate_key(new_item.item_text) in taken:
            logger.warning("ITEM_REPEAT source=%s kept slot %d: replacement repeats another item", source, idx)
            continue
        merged[idx] = new_item
    return merged


def duplicate_key(text: str) -> str:
    folded = unicodedata.normalize("NFKC", (text or "").replace("\u2019", "'")).casefold()
    kept = (c if c.isspace() or c == "'" or unicodedata.category(c)[0] in "LMN" else " " for c in folded)
    return " ".join("".join(kept).split())


def _unique_items(items: List[DraftItem]) -> List[DraftItem]:
    seen, unique = set(), []
    for it in items:
        key = duplicate_key(it.item_text)
        if key not in seen:
            seen.add(key)
            unique.append(it)
    if len(unique) < len(items):
        logger.warning("ITEM_WRITER_DUPLICATES dropped %d exact duplicate item(s)", len(items) - len(unique))
    return unique


def _wants_reverse_keying(request: UserRequest) -> bool:
    """The last clause in the user's constraints and feedback that mentions reverse keying decides."""
    wanted = False
    for clause in re.split(r"[.;:,\n]", "\n".join([*request.constraints, request.human_feedback or ""]).casefold()):
        if REVERSE_KEYING.search(clause):
            wanted = not REFUSAL.search(clause)
    return wanted


def keep_positive_keying(items: List[DraftItem], request: UserRequest) -> None:
    if _wants_reverse_keying(request):
        return
    reset = [i for i, it in enumerate(items) if it.polarity == "-"]
    for i in reset:
        items[i].polarity = "+"
    if reset:
        logger.warning("ITEM_WRITER_POLARITY_RESET %d item(s) labelled reverse-keyed set to '+': %s", len(reset), reset)


def write_items(
    request: UserRequest,
    evidence: List[EvidenceChunk],
    facet_mapping: FacetMapperResponse | None = None,
    overgenerate: bool = False,
    quota: Dict[str, int] | None = None,
    top_up: bool = True,
    deadline: float | None = None,
) -> Tuple[ItemWriterResponse, TokenUsage]:
    """Generate initial draft items, optionally guided by facet mapping.

    Args:
        request: User construct specification
        evidence: Retrieved evidence chunks
        facet_mapping: Optional facet structure from Facet Mapper agent
        overgenerate: If True, multiply request.item_count by settings.PFA_OVERGENERATE_FACTOR
            so the downstream PFA pruning step can trim weak items. Initial draft path
            sets this True; regeneration path keeps the user's exact item_count.

    Returns:
        Tuple of (ItemWriterResponse, TokenUsage)
    """
    item_count = requested = request.item_count
    if overgenerate and settings.PFA_OVERGENERATE_FACTOR > 1.0:
        # Skip entirely when the user already wants a lot of items — extra
        # validation cost isn't worth it and risks the Vercel timeout.
        if item_count >= settings.PFA_OVERGENERATE_DISABLE_ABOVE:
            logger.info(
                "ITEM_WRITER skipping over-generation (item_count=%d >= disable threshold=%d)",
                item_count, settings.PFA_OVERGENERATE_DISABLE_ABOVE,
            )
        else:
            inflated = int(round(item_count * settings.PFA_OVERGENERATE_FACTOR))
            # Hard cap on extras: prevents 10 items inflating to 20 (was the
            # production timeout cause). 10 → 13 with default factor 1.3.
            max_extras = settings.PFA_OVERGENERATE_MAX_EXTRA
            inflated = min(inflated, item_count + max_extras)
            # Cap inflation at 50 (UserRequest.item_count Pydantic max) to keep payload sane
            inflated = max(item_count, min(50, inflated))
            if inflated != item_count:
                logger.info(
                    "ITEM_WRITER over-generating items=%d (target=%d × factor=%.1f, max_extras=%d) for PFA pruning",
                    inflated, item_count, settings.PFA_OVERGENERATE_FACTOR, max_extras,
                )
                item_count = inflated
    full_mapping = facet_mapping
    if quota is None and is_multi_facet(facet_mapping):
        quota = balanced_quota(facet_mapping, item_count, floor=request.min_items_per_facet)
    quota = {name: n for name, n in (quota or {}).items() if n > 0} if is_multi_facet(facet_mapping) else {}
    if quota:
        item_count = sum(quota.values())
        request = request.model_copy(update={"item_count": item_count})
        facet_mapping = _restrict_mapping(full_mapping, quota)
        logger.info("ITEM_WRITER facet quota=%s", quota)
    typed_count = sum(1 for e in evidence if e.evidence_type)
    dim_count = sum(1 for e in evidence if e.evidence_type == "dimensions")
    logger.info(
        "ITEM_WRITER start items=%d evidence=%d typed=%d dimensions=%d model=%s",
        item_count, len(evidence), typed_count, dim_count, request.model_provider,
    )
    if typed_count < 3:
        logger.warning("EVIDENCE_QUALITY_WARNING typed_evidence=%d (< 3 minimum)", typed_count)
    if dim_count == 0 and evidence:
        logger.warning("EVIDENCE_QUALITY_WARNING no dimensions evidence found")

    if settings.APP_MODE == "mock":
        # Deterministic stub: generate simple items with citations to the first evidence chunk(s).
        citations = [e.source_id for e in evidence[:2]] or ["local:unknown#1"]
        items: List[DraftItem] = []
        previous = request.previous_items or []
        has_feedback = bool((request.human_feedback or "").strip())
        for i in range(item_count):
            baseline = previous[i] if i < len(previous) else None
            item_text = (
                f"{baseline} (Refined {i + 1})"
                if baseline and has_feedback
                else f"I feel a sense of belonging at my workplace. (Item {i + 1})"
            )
            rationale = (
                "Refined from prior human feedback while preserving construct alignment."
                if baseline and has_feedback
                else "Stubbed item for orchestration testing. Replace with Azure mode for real generation."
            )
            items.append(
                DraftItem(
                    item_text=item_text,
                    construct_name=request.construct_name,
                    rationale=rationale,
                    evidence_citations=citations,
                )
            )
        return ItemWriterResponse(items=items), TokenUsage()

    system_prompt = load_prompt("item_writer.md")

    # Load item style reference bank for quality calibration
    style_reference = None
    try:
        import pathlib
        ref_path = pathlib.Path(__file__).resolve().parent.parent.parent / "data" / "item_style_reference.md"
        if ref_path.exists():
            style_reference = ref_path.read_text(encoding="utf-8")
    except Exception:
        pass  # Non-critical; prompt has inline examples as fallback
    logger.info("STYLE_REFERENCE loaded=%s chars=%d", style_reference is not None, len(style_reference or ""))

    user_payload = {
        "user_request": request.model_dump(),
        "evidence": [e.model_dump() for e in evidence],
        "item_count": item_count,
        "facet_mapping": facet_mapping.model_dump(mode="json") if facet_mapping else None,
        "style_reference": style_reference,
    }

    messages = [
        ("system", system_prompt),
        ("human", f"Draft {item_count} items using ONLY the evidence provided.\n\nINPUT:\n{user_payload}"),
    ]

    resp, usage = invoke_structured_with_usage(
        ItemWriterResponse,
        messages,
        agent_name="item_writer",
        model_provider=request.model_provider,
        use_chatgpt_critics=request.use_chatgpt_critics,
    )
    if resp is not None:
        resp.items = _unique_items(resp.items)
    if quota and resp is not None:
        _canonical_facet_names(resp.items, full_mapping)
    if not (top_up and resp is not None and (quota or not request.previous_items)):
        return resp, usage

    for _ in range(1 if request.previous_items else TOP_UP_ROUNDS):
        if quota:
            got = facet_quota_for(resp.items, full_mapping)
            short = {name: n - got.get(name, 0) for name, n in quota.items() if got.get(name, 0) < n}
            missing = sum(short.values())
        else:
            got, short, missing = len(resp.items), None, requested - len(resp.items)
        if missing <= 0 or (deadline and deadline - time.time() < MIN_SECONDS_FOR_A_CALL):
            break
        logger.warning("ITEM_WRITER_FACET_SHORT quota=%s got=%s topping_up=%s", quota or requested, got, short or missing)
        existing = [it.item_text for it in resp.items if not short or it.facet_name in short]
        avoid = "Write new items that differ in wording and angle from these existing items:\n" + "\n".join(f"- {t}" for t in existing)
        feedback = "\n\n".join(x for x in (request.human_feedback, avoid if existing else None) if x)
        extra, extra_usage = write_items(
            request.model_copy(update={"item_count": missing, "human_feedback": feedback or None}),
            evidence,
            facet_mapping=full_mapping,
            quota=short,
            top_up=False,
        )
        usage = add_usage(usage, extra_usage)
        if extra is None:
            break
        resp.items = _unique_items(resp.items + extra.items)
    return resp, usage
