"""Semantic Scholar Graph API search connector (stdlib only, supports optional S2_API_KEY)."""
from __future__ import annotations

import urllib.error
import urllib.parse
from typing import Any, Callable

from researchpilot.common import clean_arxiv_id, clean_doi, fetch_json, s2_api_key, utc_now_iso

S2_SEARCH_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
S2_FIELDS = (
    "paperId,title,authors,year,abstract,citationCount,influentialCitationCount,"
    "venue,externalIds,openAccessPdf,url,tldr"
)


def normalize_s2_paper(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Semantic Scholar Graph API record into a ResearchPilot paper dict."""
    ext_ids = item.get("externalIds") or {}
    doi = clean_doi(ext_ids.get("DOI"))
    arxiv_id = clean_arxiv_id(ext_ids.get("ArXiv"), strip_version=True)
    if not doi and arxiv_id:
        doi = f"10.48550/arXiv.{arxiv_id}"
    authors = [
        a["name"]
        for a in (item.get("authors") or [])
        if isinstance(a, dict) and a.get("name")
    ]
    oa_pdf = (item.get("openAccessPdf") or {}).get("url")
    if not oa_pdf and arxiv_id:
        oa_pdf = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
    cited_by = item.get("citationCount")
    influential = item.get("influentialCitationCount")
    tldr = (item.get("tldr") or {}).get("text")

    paper: dict[str, Any] = {
        "title": item.get("title") or "Untitled",
        "authors": authors,
        "year": item.get("year"),
        "doi": doi,
        "url": item.get("url"),
        "abstract": item.get("abstract") or tldr,
        "claims": [],
        "methods": [],
        "limitations": [],
        "citation_status": {
            "counts_available": cited_by is not None,
            "supporting": None,
            "contrasting": None,
            "mentioning": cited_by,
        },
        "cited_by_count": cited_by,
        "influential_citations": influential,
        "open_access_url": oa_pdf,
        "venue": item.get("venue") or None,
        "s2_paper_id": item.get("paperId"),
        "source": "SemanticScholar",
        "decision": "maybe",
        "notes": "",
    }
    if arxiv_id:
        paper["arxiv_id"] = arxiv_id
        paper["arxiv_id_base"] = arxiv_id
    if tldr:
        paper["tldr"] = tldr
    return paper


def search_semanticscholar(
    query: str,
    year_from: int | None = None,
    max_results: int = 10,
    open_access: bool = False,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Search Semantic Scholar Graph API (uses S2_API_KEY / SEMANTIC_SCHOLAR_API_KEY when set)."""
    clamped = max(1, min(int(max_results), 50))
    params: dict[str, str] = {
        "query": query,
        "limit": str(clamped),
        "fields": S2_FIELDS,
    }
    if year_from is not None:
        params["year"] = f"{int(year_from)}-"
    if open_access:
        params["openAccessPdf"] = ""

    url = f"{S2_SEARCH_URL}?{urllib.parse.urlencode(params)}"
    headers = {"x-api-key": key} if (key := s2_api_key()) else None
    fetch = fetcher or fetch_json
    gaps: list[str] = []
    try:
        if headers and fetch is fetch_json:
            data = fetch(url, headers=headers, retries=1, use_cache=use_cache)
        else:
            data = fetch(url, use_cache=use_cache)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            gaps.append(
                "Semantic Scholar HTTP 429 rate-limited; set S2_API_KEY or SEMANTIC_SCHOLAR_API_KEY for dedicated quota."
            )
            data = {"data": [], "total": 0}
        else:
            raise

    items = data.get("data") if isinstance(data, dict) else []
    papers = [normalize_s2_paper(it) for it in (items or []) if isinstance(it, dict)]

    return {
        "query": query,
        "platform": "SemanticScholar",
        "api_url": url,
        "searched_at": utc_now_iso(),
        "total_results": data.get("total", len(papers)) if isinstance(data, dict) else len(papers),
        "summary": None,
        "papers": papers,
        "gaps": gaps,
    }
