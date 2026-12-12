"""HuggingFace Papers and Datasets API connectors for ML/AI/Agents/Data research (stdlib only)."""
from __future__ import annotations

import re
import urllib.parse
from typing import Any, Callable

from researchpilot.common import clean_arxiv_id, fetch_json, utc_now_iso

HF_PAPERS_SEARCH_URL = "https://huggingface.co/api/papers/search"
HF_PAPER_DETAIL_URL = "https://huggingface.co/api/papers"
HF_DATASETS_URL = "https://huggingface.co/api/datasets"
_YEAR_RE = re.compile(r"^(\d{4})")


def _extract_year(raw: str | None) -> int | None:
    if not raw:
        return None
    m = _YEAR_RE.match(raw.strip())
    return int(m.group(1)) if m else None


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if isinstance(v, (str, int, float)) and str(v).strip()]
    return []


def _dedupe_strs(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _extract_linked_ids(raw_list: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(raw_list, list):
        return ids
    for entry in raw_list:
        if isinstance(entry, str) and entry.strip():
            ids.append(entry.strip())
        elif isinstance(entry, dict):
            rid = entry.get("id") or entry.get("repoId") or entry.get("name")
            if isinstance(rid, str) and rid.strip():
                ids.append(rid.strip())
    return _dedupe_strs(ids)


def normalize_hf_paper(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize a HuggingFace Papers API search or detail record into a ResearchPilot paper dict."""
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else item
    raw_id = (paper.get("id") or "").strip()
    arxiv_base = clean_arxiv_id(raw_id, strip_version=True)
    authors = [
        a["name"]
        for a in (paper.get("authors") or [])
        if isinstance(a, dict) and a.get("name")
    ]
    published_at = paper.get("publishedAt") or item.get("publishedAt")
    year = _extract_year(published_at)
    doi = f"10.48550/arXiv.{arxiv_base}" if arxiv_base else None
    linked_datasets = _extract_linked_ids(
        paper.get("linkedDatasets") or item.get("linkedDatasets")
    )
    linked_models = _extract_linked_ids(
        paper.get("linkedModels") or item.get("linkedModels")
    )
    result: dict[str, Any] = {
        "title": " ".join((paper.get("title") or item.get("title") or "Untitled").split()),
        "authors": authors,
        "year": year,
        "published_at": published_at,
        "doi": doi,
        "url": f"https://huggingface.co/papers/{arxiv_base}" if arxiv_base else None,
        "abstract": " ".join((paper.get("summary") or item.get("summary") or "").split()) or None,
        "claims": [],
        "methods": [],
        "limitations": [],
        "open_access_url": f"https://arxiv.org/pdf/{arxiv_base}.pdf" if arxiv_base else None,
        "arxiv_id": arxiv_base,
        "arxiv_id_base": arxiv_base,
        "upvotes": paper.get("upvotes"),
        "num_comments": item.get("numComments") if item.get("numComments") is not None else paper.get("numComments"),
        "github_repo": paper.get("githubRepo") or item.get("githubRepo"),
        "github_stars": paper.get("githubStars") or item.get("githubStars"),
        "project_page": paper.get("projectPage") or item.get("projectPage"),
        "ai_summary": paper.get("ai_summary") or item.get("ai_summary"),
        "ai_keywords": paper.get("ai_keywords") or item.get("ai_keywords") or [],
        "source": "HuggingFace",
        "decision": "maybe",
        "notes": "",
    }
    if linked_datasets:
        result["linked_datasets"] = linked_datasets
    if linked_models:
        result["linked_models"] = linked_models
    return result


def search_huggingface_papers(
    query: str,
    year_from: int | None = None,
    max_results: int = 10,
    sort: str = "relevance",
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Search HuggingFace Papers for curated ML/DL/AI/Agents papers with GitHub repos and upvotes."""
    clamped = max(1, min(int(max_results), 50))
    url = f"{HF_PAPERS_SEARCH_URL}?{urllib.parse.urlencode({'q': query})}"
    fetch = fetcher or fetch_json
    raw = fetch(url, use_cache=use_cache)
    items = raw if isinstance(raw, list) else (raw.get("papers") or raw.get("results") or [])

    papers: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        paper = normalize_hf_paper(item)
        if year_from is not None and paper.get("year") is not None and paper["year"] < year_from:
            continue
        papers.append(paper)

    if sort in ("upvotes", "cited_by_count"):
        papers.sort(key=lambda p: int(p.get("upvotes") or 0), reverse=True)
    elif sort == "publication_date":
        papers.sort(key=lambda p: str(p.get("published_at") or p.get("year") or ""), reverse=True)

    papers = papers[:clamped]

    return {
        "query": query,
        "platform": "HuggingFace",
        "api_url": url,
        "searched_at": utc_now_iso(),
        "total_results": len(papers),
        "summary": None,
        "papers": papers,
        "gaps": [],
    }


def fetch_huggingface_paper(
    raw_arxiv_id: str,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch a single HuggingFace Paper record including linkedDatasets, linkedModels, and upvotes."""
    base_id = clean_arxiv_id(raw_arxiv_id, strip_version=True)
    if not base_id:
        raise ValueError(f"Invalid arXiv identifier for HuggingFace Paper lookup: {raw_arxiv_id!r}")
    url = f"{HF_PAPER_DETAIL_URL}/{urllib.parse.quote(base_id, safe='')}"
    fetch = fetcher or fetch_json
    raw = fetch(url, use_cache=use_cache)
    if not isinstance(raw, dict):
        raise ValueError(f"Unexpected HuggingFace Papers response for {base_id!r}")
    paper = normalize_hf_paper(raw)
    paper["num_total_datasets"] = raw.get("numTotalDatasets", len(paper.get("linked_datasets") or []))
    paper["num_total_models"] = raw.get("numTotalModels", len(paper.get("linked_models") or []))
    return paper


def normalize_hf_dataset(
    item: dict[str, Any],
    *,
    max_description_chars: int = 600,
    include_configs: bool = False,
) -> dict[str, Any]:
    """Normalize a HuggingFace Hub dataset API object into a structured dataset card."""
    ds_id = item.get("id") or item.get("_id")
    tags = [t for t in (item.get("tags") or []) if isinstance(t, str)]
    card = item.get("cardData") if isinstance(item.get("cardData"), dict) else {}

    licenses = _dedupe_strs(
        [t.split(":", 1)[1] for t in tags if t.startswith("license:")]
        + _as_str_list(card.get("license"))
    )
    arxiv_tags = _dedupe_strs([t.split(":", 1)[1] for t in tags if t.startswith("arxiv:")])
    task_categories = _dedupe_strs(
        _as_str_list(card.get("task_categories"))
        + [t.split(":", 1)[1] for t in tags if t.startswith("task_categories:")]
    )
    size_categories = _dedupe_strs(
        _as_str_list(card.get("size_categories"))
        + [t.split(":", 1)[1] for t in tags if t.startswith("size_categories:")]
    )
    languages = _dedupe_strs(
        _as_str_list(card.get("language"))
        + [t.split(":", 1)[1] for t in tags if t.startswith("language:")]
    )

    raw_desc = item.get("description") or card.get("pretty_name") or ""
    clean_desc = " ".join(str(raw_desc).split())
    if clean_desc and len(clean_desc) > max_description_chars:
        clean_desc = clean_desc[: max_description_chars - 3].rstrip() + "..."

    author = item.get("author")
    if not author and isinstance(ds_id, str) and "/" in ds_id:
        author = ds_id.split("/", 1)[0]

    record: dict[str, Any] = {
        "id": ds_id,
        "author": author,
        "url": f"https://huggingface.co/datasets/{ds_id}",
        "description": clean_desc or None,
        "downloads": item.get("downloads"),
        "likes": item.get("likes"),
        "created_at": item.get("createdAt"),
        "last_modified": item.get("lastModified"),
        "licenses": licenses,
        "size_categories": size_categories,
        "task_categories": task_categories,
        "languages": languages,
        "linked_arxiv_ids": arxiv_tags,
        "gated": bool(item.get("gated", False)),
        "tags": tags[:20],
    }
    if include_configs:
        raw_configs = card.get("configs")
        if isinstance(raw_configs, list):
            record["configs"] = [
                c.get("config_name") if isinstance(c, dict) else str(c)
                for c in raw_configs
                if c
            ]
        siblings = item.get("siblings")
        if isinstance(siblings, list):
            record["num_files"] = len(siblings)
    return record


def search_huggingface_datasets(
    query: str,
    limit: int = 10,
    sort: str = "downloads",
    full: bool = True,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Search HuggingFace Hub datasets for empirical data artifacts (downloads, likes, descriptions, cardData)."""
    clamped = max(1, min(int(limit), 50))
    params: dict[str, str] = {
        "search": query,
        "limit": str(clamped),
        "direction": "-1",
    }
    if full:
        params["full"] = "true"
    if sort in {"downloads", "likes", "lastModified", "trendingScore"}:
        params["sort"] = sort
    url = f"{HF_DATASETS_URL}?{urllib.parse.urlencode(params)}"
    fetch = fetcher or fetch_json
    raw = fetch(url, use_cache=use_cache)
    items = raw if isinstance(raw, list) else []

    datasets: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not (item.get("id") or item.get("_id")):
            continue
        datasets.append(normalize_hf_dataset(item))

    return {
        "query": query,
        "platform": "HuggingFaceDatasets",
        "api_url": url,
        "searched_at": utc_now_iso(),
        "total_results": len(datasets),
        "datasets": datasets,
    }


def fetch_huggingface_dataset(
    dataset_id: str,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch detailed HuggingFace Hub metadata, cardData, configs, and description for one dataset."""
    clean_id = (dataset_id or "").strip().strip("/")
    if clean_id.startswith("https://huggingface.co/datasets/"):
        clean_id = clean_id[len("https://huggingface.co/datasets/") :].strip("/")
    if not clean_id:
        raise ValueError("dataset_id must be a non-empty HuggingFace dataset repository ID.")
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in clean_id.split("/"))
    url = f"{HF_DATASETS_URL}/{encoded}"
    fetch = fetcher or fetch_json
    raw = fetch(url, use_cache=use_cache)
    if not isinstance(raw, dict):
        raise ValueError(f"Unexpected HuggingFace Dataset response for {clean_id!r}")
    record = normalize_hf_dataset(raw, max_description_chars=3000, include_configs=True)
    return {
        "platform": "HuggingFaceDatasets",
        "api_url": url,
        "fetched_at": utc_now_iso(),
        "dataset": record,
    }
