"""Derivative guard: enforce item originality against published instruments.

The item-writer prompt already asks for originality, but the underlying LLM still
reproduces well-known scale items verbatim or near-verbatim. This module detects
such reproductions by diffing each generated item against a library of published
item texts, so the pipeline can regenerate flagged items before they ship.
"""

from __future__ import annotations

import difflib
import json
import logging
import pathlib
from typing import List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken

from backend.agents.item_writer import duplicate_key
from backend.schemas import DraftItem
from backend.settings import settings

logger = logging.getLogger("lmaig.derivative_guard")

DEFAULT_LIBRARY_PATH = (
    pathlib.Path(__file__).resolve().parent.parent.parent
    / "data" / "published_item_library.json"
)


def encrypted_path(path: pathlib.Path) -> pathlib.Path:
    return path.with_name(path.name + ".enc")


def _read_library(path: pathlib.Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8")
    encrypted = encrypted_path(path)
    try:
        token = encrypted.read_bytes()
        return Fernet(settings.PUBLISHED_LIBRARY_KEY or "").decrypt(token).decode("utf-8")
    except FileNotFoundError:
        logger.warning("DERIVATIVE_GUARD library not found: %s", path)
    except (InvalidToken, ValueError):
        logger.warning("DERIVATIVE_GUARD checks nothing: PUBLISHED_LIBRARY_KEY is missing or does not open %s", encrypted)
    return "[]"


def load_published_library(path=None) -> List[Tuple[str, str]]:
    """Load published item library as [(normalized_text, instrument), ...].

    Accepts either a dict ``{instrument: [item, ...]}`` or a list of
    ``{"text": ..., "instrument": ...}`` / plain strings.
    """
    data = json.loads(_read_library(pathlib.Path(path) if path else DEFAULT_LIBRARY_PATH))
    flat: List[Tuple[str, str]] = []
    if isinstance(data, dict):
        for instrument, items in data.items():
            if isinstance(items, list):
                for text in items:
                    if isinstance(text, str) and text.strip():
                        flat.append((duplicate_key(text), instrument))
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, str):
                flat.append((duplicate_key(entry), "published"))
            elif isinstance(entry, dict):
                text = entry.get("text", "")
                if text.strip():
                    flat.append((duplicate_key(text), entry.get("instrument", "published")))
    return flat


def find_derivative_items(
    items: List[DraftItem],
    library: List[Tuple[str, str]],
    threshold: float,
) -> List[Tuple[int, str, str, float]]:
    """Return [(index, matched_published_text, instrument, ratio), ...].

    An item is flagged when its normalized similarity to ANY library entry is
    >= threshold. Only the best (highest-ratio) match per item is reported.
    """
    flagged: List[Tuple[int, str, str, float]] = []
    for i, item in enumerate(items):
        text = duplicate_key(item.item_text)
        if not text:
            continue
        best: Optional[Tuple[float, str, str]] = None
        for pub_text, instrument in library:
            ratio = difflib.SequenceMatcher(None, text, pub_text).ratio()
            if best is None or ratio > best[0]:
                best = (ratio, pub_text, instrument)
        if best is not None and best[0] >= threshold:
            flagged.append((i, best[1], best[2], best[0]))
    return flagged
