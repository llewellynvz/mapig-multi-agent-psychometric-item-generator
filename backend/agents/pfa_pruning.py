"""PFA-based item pruning.

Iteratively removes weakly-loaded items from an over-generated pool until either
target_count is reached or all remaining items load cleanly per the 4-rule
retention check (Suárez-Álvarez et al., 2026).

Hard constraints:
- For multi-dimensional constructs, never drop a facet below ``min_per_facet``
  items (default 1, the request's ``min_items_per_facet``), so facet coverage
  survives pruning. For unidimensional constructs (a single facet) this rule is
  uninformative and is bypassed.
- Cap iterations at PFA_PRUNING_MAX_ITERS to bound cost.
- Optional time-budget guard to break the loop when the Vercel budget runs low.
"""

from __future__ import annotations

import logging
import time as _time
from typing import List, Optional, Tuple

from backend.agents.item_writer import _is_multi_facet
from backend.agents.pfa_estimator import run_pfa
from backend.agents.facet_utils import facet_key
from backend.schemas import DraftItem, FacetMapperResponse, PFAResult
from backend.settings import settings

logger = logging.getLogger("lmaig.pfa_pruning")


def _facet_counts(items: List[DraftItem]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for it in items:
        key = facet_key(it.facet_name)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _unmapped_positions(items: List[DraftItem], facet_mapping: Optional[FacetMapperResponse]) -> List[int]:
    if not _is_multi_facet(facet_mapping):
        return []
    names = {facet_key(f.facet_name) for f in facet_mapping.facets}
    return [i for i, it in enumerate(items) if facet_key(it.facet_name) not in names]


def _uva_redundancy_scores(items: List[DraftItem]) -> dict[int, float]:
    """Per-item max weighted topological overlap (UVA) on the semantic network,
    computed once on the original pool. Used as a drop-priority tie-breaker:
    among near-equally weak items, the more redundant one drops first.
    Returns an empty dict when embeddings are unavailable (e.g. mock mode).

    Embeddings are NOT polarity-flipped here: redundancy is about shared
    content, and flipping would turn a reverse-keyed item's similarity to its
    same-topic siblings negative and cut it out of the network. wTO runs on
    the same partial-correlation network as the semantic EGA's UVA."""
    try:
        from backend.agents.correlation_estimator import (
            compute_cosine_similarity_matrix,
            embed_items_sync,
        )
        from backend.analytics.ega import (
            semantic_uva_adjacency,
            weighted_topological_overlap,
        )

        embeddings = embed_items_sync(
            [it.item_text for it in items], model=settings.PFA_EMBEDDING_MODEL
        )
        sim = compute_cosine_similarity_matrix(embeddings)
        adjacency = semantic_uva_adjacency(sim)
        if adjacency is None:
            return {}
        wto = weighted_topological_overlap(adjacency)
        return {i: float(wto[i].max()) for i in range(len(items))}
    except Exception as e:
        logger.info("UVA tie-breaker unavailable (%s); pruning on loadings only", e)
        return {}


def prune_items(
    items: List[DraftItem],
    facet_mapping: Optional[FacetMapperResponse],
    target_count: int,
    max_iters: Optional[int] = None,
    deadline: Optional[float] = None,
    min_per_facet: int = 1,
) -> Tuple[List[DraftItem], List[int], PFAResult]:
    """Iteratively prune items via PFA until target_count reached or all clean.

    Args:
        items: Over-generated pool of items.
        facet_mapping: Used by PFA to derive expected factor structure + labels.
        target_count: Desired final count.
        min_per_facet: Floor no facet is pruned below (multi-dimensional only).
        max_iters: Override settings.PFA_PRUNING_MAX_ITERS for testing.
        deadline: Optional Unix timestamp (time.time() + budget) after which
            the loop must stop to preserve the Vercel budget for downstream
            steps. Configured by `settings.PFA_PRUNING_MIN_REMAINING_SECS`
            on the caller side.

    Returns:
        (kept_items, dropped_original_indices, final_pfa_result).
    """
    # Pruning budget should be at least enough to reach the target (each iter drops 1 item).
    # Use settings.PFA_PRUNING_MAX_ITERS as a floor; if we have more excess than that,
    # raise the cap so we don't stop prematurely.
    if max_iters is None:
        max_iters = max(settings.PFA_PRUNING_MAX_ITERS, len(items) - target_count + 2)

    # For unidimensional constructs the "≥1 item per facet" rule reduces to
    # "keep at least one item total" — uninformative and overly restrictive
    # when items have inconsistent facet_name values from the regen path.
    # Bypass the constraint so pruning can always drop the weakest item.
    is_unidimensional = bool(
        facet_mapping is not None
        and getattr(facet_mapping, "is_unidimensional", False)
    )

    if len(items) <= target_count:
        logger.info(
            "PFA pruning skipped: have %d items, target=%d (already at or below target)",
            len(items), target_count,
        )
        result = run_pfa(items, facet_mapping=facet_mapping)
        return items, [], result

    # Track original indices so we can report what was dropped relative to the input list
    current = list(items)
    original_index_of: List[int] = list(range(len(items)))
    dropped_original_indices: List[int] = []
    redundancy_of: dict[int, float] = _uva_redundancy_scores(items)

    unmapped = _unmapped_positions(current, facet_mapping)[: len(current) - target_count]
    for pos in reversed(unmapped):
        dropped_original_indices.append(original_index_of[pos])
        del current[pos]
        del original_index_of[pos]
    if unmapped:
        logger.warning("PFA_PRUNING_UNMAPPED dropped %d item(s) with no mapped facet before pruning", len(unmapped))

    for iteration in range(max_iters):
        if len(current) <= target_count:
            logger.info("PFA pruning hit target_count=%d at iteration=%d", target_count, iteration)
            break

        # Time-budget guard: stop pruning if we've eaten into the finalize budget.
        if deadline is not None:
            remaining = deadline - _time.time()
            if remaining < settings.PFA_PRUNING_MIN_REMAINING_SECS:
                logger.warning(
                    "PFA_PRUNING_BUDGET remaining=%.0fs (<%ds) — stopping pruning at iteration=%d "
                    "to preserve finalize budget. kept=%d target=%d",
                    remaining, settings.PFA_PRUNING_MIN_REMAINING_SECS,
                    iteration, len(current), target_count,
                )
                break

        result = run_pfa(current, facet_mapping=facet_mapping)

        if not result.loadings:
            logger.warning("PFA pruning: PFA returned no loadings; aborting prune loop")
            break

        # Prefer items that fail retention checks; then fall back to the
        # weakest-loaded clean items. Continuing to drop until target_count is
        # reached even when remaining items all "load cleanly" — the user
        # requested a specific count. Clean items stay in the candidate list
        # behind the weak ones, so a weak item blocked by its facet floor does
        # not stop pruning while clean items in facets above the floor remain.
        # Bucketed weakest-first (loadings rounded to 0.01); within a bucket
        # the more UVA-redundant item drops first.
        def _drop_order(fl):
            return (
                round(fl.primary_loading, 2),
                -redundancy_of.get(original_index_of[fl.item_index], 0.0),
            )

        weak = sorted(
            (fl for fl in result.loadings if not fl.is_well_loaded), key=_drop_order
        )
        clean = sorted(
            (fl for fl in result.loadings if fl.is_well_loaded), key=_drop_order
        )
        candidates = weak + clean
        if not weak:
            logger.info(
                "PFA pruning iter=%d: all items load cleanly, dropping weakest by primary_loading",
                iteration,
            )

        # Facet-preservation: only enforce for multi-dimensional constructs.
        # Unidimensional constructs have a single facet, so the rule reduces
        # to "keep ≥ 1 item total" which is uninformative and was blocking
        # valid drops when regen-replaced items had inconsistent facet_name.
        item_to_drop_idx: Optional[int] = None
        if is_unidimensional:
            # No facet check — drop the weakest candidate.
            item_to_drop_idx = candidates[0].item_index
        else:
            facet_counts = _facet_counts(current)
            for cand in candidates:
                if facet_counts.get(facet_key(cand.facet_name), 0) > min_per_facet:
                    item_to_drop_idx = cand.item_index
                    if weak and cand.is_well_loaded:
                        logger.info(
                            "PFA pruning iter=%d: every weak item's facet is at its floor of %d — "
                            "dropping weakest clean item idx=%d facet=%s instead.",
                            iteration, min_per_facet, cand.item_index, cand.facet_name,
                        )
                    break
                elif not cand.is_well_loaded:
                    logger.warning(
                        "PFA pruning: would drop weak item idx=%d facet=%s, but that facet is at "
                        "its floor of %d — skipping (facet preservation constraint).",
                        cand.item_index, cand.facet_name, min_per_facet,
                    )

        if item_to_drop_idx is None:
            logger.info(
                "PFA pruning: no droppable candidates (every facet is at the floor of %d). "
                "Stopping with %d items against target=%d.",
                min_per_facet, len(current), target_count,
            )
            break

        dropped_original_indices.append(original_index_of[item_to_drop_idx])
        del current[item_to_drop_idx]
        del original_index_of[item_to_drop_idx]

        logger.info(
            "PFA pruning iter=%d dropped_idx_in_pool=%d remaining=%d",
            iteration, item_to_drop_idx, len(current),
        )

    # Final PFA pass on remaining set so we report correct loadings + verdict
    final_result = run_pfa(
        current,
        facet_mapping=facet_mapping,
        items_dropped=dropped_original_indices,
    )

    logger.info(
        "PFA pruning complete: kept=%d dropped=%d verdict=%s recovery=%s rmsr=%s",
        len(current), len(dropped_original_indices),
        final_result.fit_verdict, final_result.factor_recovery_rate, final_result.rmsr,
    )

    return current, dropped_original_indices, final_result
