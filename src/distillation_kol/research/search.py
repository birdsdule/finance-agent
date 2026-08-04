"""Tavily web search client (plain REST via httpx — no extra dependency).

Tavily is an LLM-oriented search API. We use the /search endpoint and keep a
compact list of results. Failures are raised so callers can decide to continue.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .. import config

log = logging.getLogger(__name__)


@dataclass
class SearchResult:
    title: str
    url: str
    content: str  # Tavily's extracted snippet/answer chunk


def tavily_search(query: str, max_results: int | None = None, *, api_key: str | None = None) -> list[SearchResult]:
    """Run one Tavily search. Returns [] on empty; raises on missing key / HTTP error."""
    import httpx

    key = api_key if api_key is not None else config.TAVILY_API_KEY
    if not key:
        raise RuntimeError(
            "TAVILY_API_KEY is not set. Add it to .env to enable `dkol research` web lookups."
        )
    k = max_results or config.RESEARCH_MAX_RESULTS
    payload = {
        "api_key": key,
        "query": query,
        "max_results": k,
        "search_depth": "advanced",
        "include_answer": False,
    }
    resp = httpx.post(f"{config.TAVILY_BASE}/search", json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    out: list[SearchResult] = []
    for r in (data.get("results") or [])[:k]:
        url = (r.get("url") or "").strip()
        if not url:
            continue
        out.append(
            SearchResult(
                title=(r.get("title") or url).strip(),
                url=url,
                content=(r.get("content") or "").strip(),
            )
        )
    return out


def search_many(queries: list[str], max_results: int | None = None, *, search=None) -> list[SearchResult]:
    """Run several queries, dedupe by URL, and tolerate per-query failures.

    `search` defaults to tavily_search (injectable for tests).
    """
    if search is None:
        search = tavily_search
    seen: set[str] = set()
    out: list[SearchResult] = []
    for q in queries:
        try:
            results = search(q, max_results)
        except Exception as e:  # noqa: BLE001 - one bad query shouldn't kill the batch
            log.warning("web search failed for %r: %s", q, e)
            continue
        for r in results:
            if r.url in seen:
                continue
            seen.add(r.url)
            out.append(r)
    return out
