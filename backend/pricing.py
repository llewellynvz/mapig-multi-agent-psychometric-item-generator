"""Per-call USD cost for the audit trail.

OpenRouter replies carry the billed cost, which is used as given. Other calls
are priced at the providers' standard list prices per million tokens, checked
2026-12-21 on platform.claude.com/docs/en/about-claude/pricing and
developers.openai.com/api/docs/models. Input token counts include cache reads
and cache writes, and output counts include reasoning.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

from backend.agents.llm_utils import TokenUsage

# (input, cache read, cache write, output)
MODEL_PRICES_PER_MTOK: dict[str, Tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.0, 0.20, 5.0, 20.0),
    "claude-opus-4-6": (5.0, 0.50, 6.25, 25.0),
    "claude-sonnet-5-5": (2.0, 0.10, 2.50, 10.0),
    "claude-sonnet-4-6": (3.0, 0.30, 3.75, 15.0),
    "gpt-5-2": (1.75, 0.175, 1.75, 14.0),
    "gpt-5-4-mini": (0.75, 0.075, 0.75, 4.50),
}


def _price_key(model_name: str) -> str:
    name = model_name.lower().rsplit("/", 1)[-1].replace(".", "-")
    return re.sub(r"-\d{4}-?\d{2}-?\d{2}$", "", name)


def call_cost(usage: TokenUsage) -> Optional[Tuple[float, float]]:
    """(cost, cache saving) in USD for one call, or None when the model has no price."""
    prices = MODEL_PRICES_PER_MTOK.get(_price_key(usage.model_name))
    if prices is None:
        return None if usage.cost_usd is None else (usage.cost_usd, 0.0)
    rate_in, rate_read, rate_write, rate_out = prices
    read, write = usage.cache_read_input_tokens, usage.cache_creation_input_tokens
    saving = (read * (rate_in - rate_read) - write * (rate_write - rate_in)) / 1_000_000
    if usage.cost_usd is not None:
        return usage.cost_usd, saving
    fresh = usage.input_tokens - read - write
    cost = (fresh * rate_in + read * rate_read + write * rate_write + usage.output_tokens * rate_out) / 1_000_000
    return cost, saving
