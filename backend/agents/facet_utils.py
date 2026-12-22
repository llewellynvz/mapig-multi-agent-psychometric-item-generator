from __future__ import annotations

from typing import Optional

from backend.schemas import FacetMapperResponse

MAX_ITEMS_PER_RUN = 50


def is_multi_facet(facet_mapping: Optional[FacetMapperResponse]) -> bool:
    return bool(facet_mapping and not facet_mapping.is_unidimensional and len(facet_mapping.facets) > 1)


def items_per_facet(facet_mapping: FacetMapperResponse, requested: int, floor: int) -> int:
    """The requested number, or the floor when that is higher, lowered evenly to stay within MAX_ITEMS_PER_RUN."""
    if not is_multi_facet(facet_mapping):
        return min(requested, MAX_ITEMS_PER_RUN)
    return max(1, min(max(requested, floor), MAX_ITEMS_PER_RUN // len(facet_mapping.facets)))


def facet_key(name: Optional[str]) -> str:
    """Comparison key for facet names: case- and whitespace-insensitive.

    Regenerated or revised items can come back as "belonging " or "Belonging";
    every facet count and facet match must treat those as the same facet.
    """
    return " ".join((name or "").split()).casefold()
