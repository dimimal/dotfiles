"""Federated academic search and cross-source metadata-preserving deduplication."""
from __future__ import annotations

import copy
from typing import Any

from researchpilot.common import paper_aliases, paper_key, utc_now_iso
from researchpilot.sources.arxiv import search_arxiv
from researchpilot.sources.huggingface import search_huggingface_papers
from researchpilot.sources.openreview import search_openreview
from researchpilot.sources.semanticscholar import search_semanticscholar

try:
    from researchpilot.sources.openalex import search_openalex
except ImportError:
    search_openalex = None  # type: ignore[assignment]

_SUPPORTED_SOURCES = ("openalex", "arxiv")
ALL_SOURCES = ("openalex", "arxiv", "huggingface", "openreview", "semanticscholar")
CS_ML_SOURCES = ("openalex", "arxiv", "huggingface", "openreview")
_ARXIV_SORTS = {"relevance", "submittedDate", "lastUpdatedDate"}


def _is_missing(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _merge_paper(existing: dict[str, Any], candidate: dict[str, Any]) -> None:
    """Merge missing metadata from candidate into existing paper dict."""
    if (
        existing.get("title") in (None, "", "Untitled")
        and candidate.get("title") not in (None, "", "Untitled")
    ):
        existing["title"] = candidate["title"]

    # Track all contributing sources
    existing_sources: list[str] = list(existing.get("sources") or [])
    if existing.get("source") and existing["source"] not in existing_sources:
        existing_sources.append(existing["source"])
    for cand_src in [candidate.get("source"), *(candidate.get("sources") or [])]:
        if cand_src and cand_src not in existing_sources:
            existing_sources.append(cand_src)
    if existing_sources:
        existing["sources"] = existing_sources

    existing_cs = existing.get("citation_status")
    candidate_cs = candidate.get("citation_status")
    if (
        isinstance(existing_cs, dict)
        and not existing_cs.get("counts_available")
        and isinstance(candidate_cs, dict)
        and candidate_cs.get("counts_available")
    ):
        existing["citation_status"] = copy.deepcopy(candidate_cs)

    # Prefer a longer non-empty abstract if existing abstract is truncated/short
    ex_abs = existing.get("abstract") or ""
    cand_abs = candidate.get("abstract") or ""
    if isinstance(ex_abs, str) and isinstance(cand_abs, str) and len(cand_abs) > len(ex_abs) + 40:
        existing["abstract"] = cand_abs

    # Propagate retraction flags conservatively
    if candidate.get("retracted"):
        existing["retracted"] = True
        existing["decision"] = "reject"

    for key, val in candidate.items():
        if key == "sources" or _is_missing(val):
            continue
        if key not in existing or _is_missing(existing.get(key)):
            existing[key] = copy.deepcopy(val)


def dedupe_papers(papers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate papers across DOI, base arXiv ID, OpenReview ID, and normalized title+year."""
    alias_to_index: dict[str, int] = {}
    out: list[dict[str, Any]] = []

    for paper in papers:
        item = copy.deepcopy(paper)
        aliases = paper_aliases(item)
        primary = paper_key(item)
        if primary and primary not in aliases:
            aliases.insert(0, primary)

        if not aliases:
            out.append(item)
            continue

        matched_idx: int | None = None
        for alias in aliases:
            if alias in alias_to_index:
                matched_idx = alias_to_index[alias]
                break

        if matched_idx is not None:
            _merge_paper(out[matched_idx], item)
            for alias in paper_aliases(out[matched_idx]):
                alias_to_index.setdefault(alias, matched_idx)
            for alias in aliases:
                alias_to_index.setdefault(alias, matched_idx)
            continue

        idx = len(out)
        if item.get("source") and not item.get("sources"):
            item["sources"] = [item["source"]]
        out.append(item)
        for alias in aliases:
            alias_to_index[alias] = idx

    return out


def _map_arxiv_sort(sort: str) -> str:
    if sort == "publication_date":
        return "submittedDate"
    if sort in _ARXIV_SORTS:
        return sort
    return "relevance"


def federated_search(
    query: str,
    sources: list[str] | None = None,
    year_from: int = 2000,
    per_page: int = 10,
    sort: str = "relevance",
    open_access: bool = False,
    email: str | None = None,
    use_cache: bool = True,
    categories: list[str] | None = None,
    work_types: str | None = None,
    openreview_venue: str | None = None,
) -> dict[str, Any]:
    """Search across supported academic sources and return a deduplicated evidence card."""
    if sources is None:
        req_sources = list(_SUPPORTED_SOURCES)
    else:
        expanded: list[str] = []
        for s in sources:
            tok = (s or "").strip().lower()
            if tok == "cs":
                expanded.extend(CS_ML_SOURCES)
            elif tok == "all":
                expanded.extend(ALL_SOURCES)
            elif tok:
                expanded.append(tok)
        req_sources = list(dict.fromkeys(expanded))

    used_sources: list[str] = []
    raw_papers: list[dict[str, Any]] = []
    gaps: list[str] = []

    for src in req_sources:
        try:
            if src == "openalex":
                oa_fn = search_openalex
                if oa_fn is None:
                    from researchpilot.sources.openalex import (
                        search_openalex as oa_fn,
                    )
                res = oa_fn(
                    query=query,
                    year_from=year_from,
                    per_page=per_page,
                    sort=sort,
                    open_access=open_access,
                    email=email,
                    use_cache=use_cache,
                    work_types=work_types,
                )
            elif src == "arxiv":
                res = search_arxiv(
                    query=query,
                    year_from=year_from,
                    max_results=per_page,
                    sort_by=_map_arxiv_sort(sort),
                    categories=categories,
                    use_cache=use_cache,
                )
            elif src in ("huggingface", "hf", "hf_papers"):
                res = search_huggingface_papers(
                    query=query,
                    year_from=year_from,
                    max_results=per_page,
                    sort=sort,
                    use_cache=use_cache,
                )
            elif src == "openreview":
                res = search_openreview(
                    query=query,
                    year_from=year_from,
                    max_results=per_page,
                    venue_group=openreview_venue,
                    use_cache=use_cache,
                )
            elif src in ("semanticscholar", "s2"):
                res = search_semanticscholar(
                    query=query,
                    year_from=year_from,
                    max_results=per_page,
                    open_access=open_access,
                    use_cache=use_cache,
                )
            else:
                gaps.append(f"Unsupported source: {src}")
                continue
        except Exception as exc:
            gaps.append(f"{src} search failed: {exc}")
            continue

        used_sources.append(src)
        raw_papers.extend(res.get("papers", []))
        gaps.extend(res.get("gaps", []))

    merged = dedupe_papers(raw_papers)
    return {
        "query": query,
        "platform": "+".join(used_sources) or "ResearchPilot",
        "sources_requested": req_sources,
        "sources_succeeded": used_sources,
        "searched_at": utc_now_iso(),
        "total_results": len(merged),
        "summary": None,
        "papers": merged,
        "gaps": gaps,
    }
