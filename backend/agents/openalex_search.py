from __future__ import annotations

import logging
from typing import Dict, List

import httpx

from backend.agents.llm_factory import get_chat_model
from backend.agents.prompt_loader import load_prompt
from backend.agents.web_surfer import _process_perplexity_response, _source_id, _synthesize_theoretical_query
from backend.schemas import EvidenceChunk, RetrievalResponse, UserRequest
from backend.settings import settings

log = logging.getLogger("lmaig.openalex_search")

_OPENALEX_URL = "https://api.openalex.org/works"
_PER_QUERY = 15


def _abstract(inverted: Dict[str, List[int]] | None) -> str:
    if not inverted:
        return ""
    positions = [(i, word) for word, idx in inverted.items() for i in idx]
    return " ".join(word for _, word in sorted(positions))


def _search(query: str) -> List[dict]:
    params = {
        "search": query,
        "filter": "has_abstract:true,type:article|review",
        "per_page": _PER_QUERY,
        "select": "id,doi,display_name,publication_year,abstract_inverted_index",
    }
    headers = {"Authorization": f"Bearer {settings.OPENALEX_API_KEY}"} if settings.OPENALEX_API_KEY else {}
    with httpx.Client(timeout=60) as client:
        resp = client.get(_OPENALEX_URL, params=params, headers=headers)
    if resp.is_error:
        raise RuntimeError(f"OpenAlex HTTP {resp.status_code}")
    works = []
    for w in resp.json().get("results", []):
        text = _abstract(w.get("abstract_inverted_index"))
        if text:
            works.append({"url": w.get("doi") or w["id"], "title": w.get("display_name") or "Untitled",
                          "year": w.get("publication_year"), "snippet": text})
    return works


def _condense(request: UserRequest, results: List[dict]) -> List[EvidenceChunk]:
    """Evidence the chat model picks from the abstracts. Empty in mock mode and when the call fails."""
    if settings.APP_MODE == "mock":
        return []
    boundary = f"Boundary exclusions: {request.construct_exclusions}.\n" if request.construct_exclusions else ""
    exclude = " Avoid or exclude: " + ", ".join(request.exclude_sources) + "." if request.exclude_sources else ""
    sources = "\n\n".join(
        f"[{i + 1}] {w['title']} ({w['year']}). {w['url']}\n{w['snippet']}" for i, w in enumerate(results)
    )
    query = (
        _synthesize_theoretical_query(request, boundary, exclude)
        + "\n\nUse ONLY the sources below. Set url_or_docref to the source's URL.\n\nSOURCES:\n" + sources
    )
    try:
        reply = get_chat_model().invoke([("system", load_prompt("web_surfer.md")), ("human", query)])
    except Exception as e:
        log.warning("OPENALEX_CONDENSE failed: %s", type(e).__name__)
        return []
    return _process_perplexity_response(
        {"choices": [{"message": {"content": reply.content}}], "search_results": results}
    )


def surf_openalex(request: UserRequest) -> RetrievalResponse:
    """Retrieve evidence from OpenAlex abstracts, condensed by the configured chat model."""
    works: Dict[str, dict] = {}
    try:
        for query in (request.construct_name, f"{request.construct_name} definition dimensions theory"):
            for w in _search(query):
                works.setdefault(w["url"], w)
    except (httpx.HTTPError, RuntimeError, ValueError) as e:
        log.warning("OPENALEX_SEARCH failed: %s", type(e).__name__ if isinstance(e, httpx.HTTPError) else e)
    results = list(works.values())
    log.info("OPENALEX_SEARCH works=%d", len(results))
    if not results:
        return RetrievalResponse(evidence=[])

    parsed = _condense(request, results)
    evidence: List[EvidenceChunk] = []
    seen_ids = set()
    for e in parsed:
        work = works.get(e.url_or_docref)
        if work and e.source_id not in seen_ids and e.quote.strip() and " ".join(e.quote.split()).lower() in " ".join(work["snippet"].split()).lower():
            e.title = work["title"]
            evidence.append(e)
            seen_ids.add(e.source_id)
    seen_urls = {e.url_or_docref for e in evidence}
    for w in results:
        if len(evidence) >= settings.EVIDENCE_MIN_CHUNKS:
            break
        if w["url"] in seen_urls:
            continue
        evidence.append(EvidenceChunk(
            source_id=_source_id(w["url"]), title=w["title"],
            snippet=w["snippet"][:240] + ("…" if len(w["snippet"]) > 240 else ""),
            url_or_docref=w["url"], quote=w["snippet"][:500],
        ))
        seen_urls.add(w["url"])
    log.info("OPENALEX_EVIDENCE chunks=%d dropped_unlisted=%d", len(evidence), len(parsed) - len(seen_ids))
    return RetrievalResponse(evidence=evidence)
