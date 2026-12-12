"""Stdlib-only Model Context Protocol (MCP) stdio server for ResearchPilot."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from researchpilot import __version__
from researchpilot.audit import audit_draft
from researchpilot.exporters import export_papers
from researchpilot.memory import (
    add_metadata,
    add_papers,
    annotate_paper,
    get_summary,
    init_memory,
    load_memory,
    set_decision,
)
from researchpilot.search import federated_search
from researchpilot.sources.arxiv import fetch_arxiv_paper_text
from researchpilot.sources.crossref import validate_doi
from researchpilot.sources.huggingface import (
    fetch_huggingface_dataset,
    fetch_huggingface_paper,
    search_huggingface_datasets,
)
from researchpilot.sources.openalex import expand_dois
from researchpilot.sources.openreview import fetch_openreview_reviews
from researchpilot.sources.unpaywall import lookup_open_access

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO: dict[str, str] = {"name": "researchpilot", "version": __version__}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "research_search",
        "description": (
            "Search academic literature across OpenAlex, arXiv, HuggingFace Papers, "
            "OpenReview, and Semantic Scholar with cross-source deduplication."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query string.",
                },
                "sources": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "openalex",
                            "arxiv",
                            "huggingface",
                            "openreview",
                            "semanticscholar",
                            "cs",
                            "all",
                        ],
                    },
                    "description": (
                        "Sources to query (default: ['openalex', 'arxiv']; "
                        "'cs' expands to openalex+arxiv+huggingface+openreview)."
                    ),
                },
                "year_from": {
                    "type": "integer",
                    "default": 2000,
                    "description": "Earliest publication year to include.",
                },
                "per_page": {
                    "type": "integer",
                    "default": 10,
                    "description": "Maximum results per source.",
                },
                "sort": {
                    "type": "string",
                    "default": "relevance",
                    "description": "Sort field ('relevance', 'cited_by_count', 'publication_date').",
                },
                "categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional arXiv subject categories (e.g. ['cs.AI', 'cs.LG', 'cs.CL']).",
                },
                "work_types": {
                    "type": "string",
                    "description": "Optional OpenAlex work type filter (e.g. 'article|conference-paper|preprint').",
                },
                "openreview_venue": {
                    "type": "string",
                    "description": "Optional OpenReview venue group prefix (e.g. 'ICLR.cc', 'NeurIPS.cc', 'ICML.cc').",
                },
                "open_access": {
                    "type": "boolean",
                    "default": False,
                    "description": "Filter for open-access works where supported.",
                },
                "email": {
                    "type": "string",
                    "description": "Optional polite-pool contact email (overrides RESEARCHPILOT_EMAIL).",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "research_validate",
        "description": (
            "Validate one DOI or a list of DOIs via CrossRef (retraction check, "
            "citation count, risk level) and optionally Semantic Scholar."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "Single DOI or doi.org URL to validate.",
                },
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of DOIs to validate.",
                },
                "semantic": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also query Semantic Scholar for influential citation counts.",
                },
                "email": {
                    "type": "string",
                    "description": "Optional polite-pool contact email.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "research_expand",
        "description": (
            "Perform forward (citing) and/or backward (referenced) citation "
            "snowballing from seed DOIs via OpenAlex."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "List of seed DOIs to expand.",
                },
                "direction": {
                    "type": "string",
                    "enum": ["forward", "backward", "both"],
                    "default": "both",
                    "description": "Citation expansion direction.",
                },
                "per_page": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum related works per direction per seed.",
                },
                "year_from": {
                    "type": "integer",
                    "description": "Optional earliest publication year filter.",
                },
                "email": {
                    "type": "string",
                    "description": "Optional polite-pool contact email.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": ["dois"],
        },
    },
    {
        "name": "research_open_access",
        "description": "Look up legal open-access PDF and landing URLs for a DOI via Unpaywall.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doi": {
                    "type": "string",
                    "description": "DOI or doi.org URL to look up.",
                },
                "email": {
                    "type": "string",
                    "description": "Contact email required by Unpaywall (or set RESEARCHPILOT_EMAIL).",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": ["doi"],
        },
    },
    {
        "name": "research_audit_draft",
        "description": (
            "Audit draft text for DOIs and parenthetical author-year citations, "
            "checking alignment with thesis memory and optionally verifying online."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Draft manuscript text (Markdown, LaTeX, or plain text).",
                },
                "memory_path": {
                    "type": "string",
                    "description": "Optional path to thesis-memory.json for alignment checking.",
                },
                "verify_online": {
                    "type": "boolean",
                    "default": False,
                    "description": "Verify extracted DOIs online via CrossRef.",
                },
                "semantic": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include Semantic Scholar influential counts during online verification.",
                },
                "email": {
                    "type": "string",
                    "description": "Optional polite-pool contact email.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "thesis_memory_manage",
        "description": (
            "Initialize, update, screen, annotate (claims/methods/limitations), "
            "or inspect a thesis-memory.json file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["init", "add", "decide", "annotate", "meta", "status"],
                    "description": "Memory operation to perform.",
                },
                "path": {
                    "type": "string",
                    "description": "Path to thesis-memory.json.",
                },
                "topic": {
                    "type": "string",
                    "description": "Research topic (required for action='init').",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "Overwrite existing memory file when action='init'.",
                },
                "papers": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of paper objects to add (for action='add').",
                },
                "identifier": {
                    "type": "string",
                    "description": "DOI, arXiv ID, paper_key, or title to match (for action='decide'/'annotate').",
                },
                "decision": {
                    "type": "string",
                    "enum": ["keep", "maybe", "reject"],
                    "description": "Screening decision (for action='decide' or optional in 'annotate').",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional screening note (for action='decide'/'annotate').",
                },
                "claims": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extracted claims to attach (for action='annotate').",
                },
                "methods": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extracted methods to attach (for action='annotate').",
                },
                "limitations": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extracted limitations to attach (for action='annotate').",
                },
                "venue": {
                    "type": "string",
                    "description": "Publication venue to attach (for action='annotate').",
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Useful keywords to append (for action='meta').",
                },
                "authors": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Authors to watch to append (for action='meta').",
                },
                "open_questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Open research questions to append (for action='meta').",
                },
            },
            "required": ["action", "path"],
        },
    },
    {
        "name": "thesis_export",
        "description": (
            "Export papers from an evidence-card or thesis-memory JSON file or inline "
            "dict to bibtex, markdown, ris, or matrix format."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["bibtex", "markdown", "ris", "matrix"],
                    "default": "bibtex",
                    "description": "Target export format.",
                },
                "only_accepted": {
                    "type": "boolean",
                    "default": False,
                    "description": "Export only accepted/kept papers.",
                },
                "input_path": {
                    "type": "string",
                    "description": "Path to an evidence-card or thesis-memory JSON file.",
                },
                "data": {
                    "type": "object",
                    "description": "Inline evidence-card or thesis-memory JSON object.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "research_read_paper",
        "description": (
            "Fetch readable full text from arXiv HTML (with HuggingFace linked datasets/models "
            "and abstract fallback) and/or public peer reviews & decisions from OpenReview API v2 "
            "(supports forum ID or zero-auth title lookup)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "arxiv_id": {
                    "type": "string",
                    "description": "arXiv ID, URL, or 10.48550/arXiv.* DOI to read.",
                },
                "openreview_id": {
                    "type": "string",
                    "description": "OpenReview forum ID or forum URL to fetch peer reviews for.",
                },
                "title": {
                    "type": "string",
                    "description": (
                        "Paper title for zero-auth OpenReview API v2 peer-review lookup "
                        "(also used as automatic fallback when /notes?forum= returns a bot challenge)."
                    ),
                },
                "include_reviews": {
                    "type": "boolean",
                    "default": False,
                    "description": "When reading an arXiv paper, also fetch OpenReview v2 peer reviews by its title.",
                },
                "include_hf": {
                    "type": "boolean",
                    "default": True,
                    "description": "When reading an arXiv paper, also attach HuggingFace linked datasets/models/upvotes.",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 30000,
                    "description": "Maximum characters to return for arXiv full text.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "research_search_datasets",
        "description": (
            "Search HuggingFace Hub datasets (with full descriptions, size/task/language cardData, "
            "downloads, likes, licenses, and linked arXiv IDs) or inspect a single dataset by dataset_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Dataset search query string (omit when providing dataset_id).",
                },
                "dataset_id": {
                    "type": "string",
                    "description": "Exact HuggingFace dataset repo ID (e.g. 'Salesforce/xlam-function-calling-60k') to fetch full cardData & configs.",
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "Maximum number of datasets to return (1-50).",
                },
                "sort": {
                    "type": "string",
                    "enum": ["downloads", "likes", "lastModified", "trendingScore"],
                    "default": "downloads",
                    "description": "Sort field for dataset results.",
                },
                "use_cache": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to use local HTTP disk cache.",
                },
            },
            "required": [],
        },
    },
]


def _require_non_empty_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"'{key}' must be a non-empty string.")
    return value.strip()


def _optional_str(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"'{key}' must be a string.")
    stripped = value.strip()
    return stripped or None


def _optional_int(arguments: dict[str, Any], key: str, default: int | None = None) -> int | None:
    if key not in arguments or arguments[key] is None:
        return default
    value = arguments[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"'{key}' must be an integer.")
    return value


def _optional_bool(arguments: dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    value = arguments[key]
    if not isinstance(value, bool):
        raise ValueError(f"'{key}' must be a boolean.")
    return value


def _optional_str_list(arguments: dict[str, Any], key: str) -> list[str] | None:
    if key not in arguments or arguments[key] is None:
        return None
    value = arguments[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"'{key}' must be a list of strings.")
    return list(value)


def _handle_research_search(arguments: dict[str, Any]) -> dict[str, Any]:
    query = _require_non_empty_str(arguments, "query")
    sources = _optional_str_list(arguments, "sources")
    year_from = _optional_int(arguments, "year_from", default=2000)
    per_page = _optional_int(arguments, "per_page", default=10)
    sort = _optional_str(arguments, "sort") or "relevance"
    categories = _optional_str_list(arguments, "categories")
    work_types = _optional_str(arguments, "work_types")
    openreview_venue = _optional_str(arguments, "openreview_venue")
    open_access = _optional_bool(arguments, "open_access", default=False)
    email = _optional_str(arguments, "email")
    use_cache = _optional_bool(arguments, "use_cache", default=True)
    assert year_from is not None and per_page is not None

    return federated_search(
        query=query,
        sources=sources,
        year_from=year_from,
        per_page=per_page,
        sort=sort,
        open_access=open_access,
        email=email,
        use_cache=use_cache,
        categories=categories,
        work_types=work_types,
        openreview_venue=openreview_venue,
    )


def _handle_research_validate(arguments: dict[str, Any]) -> dict[str, Any]:
    doi = _optional_str(arguments, "doi")
    dois = _optional_str_list(arguments, "dois")
    semantic = _optional_bool(arguments, "semantic", default=False)
    email = _optional_str(arguments, "email")
    use_cache = _optional_bool(arguments, "use_cache", default=True)

    if doi is not None and dois is None:
        return validate_doi(
            doi,
            email=email,
            semantic=semantic,
            use_cache=use_cache,
        )

    targets: list[str] = []
    if doi is not None:
        targets.append(doi)
    if dois is not None:
        targets.extend(d for d in dois if d.strip())

    if not targets:
        raise ValueError("Either 'doi' or a non-empty 'dois' list must be provided.")

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for target in targets:
        try:
            results.append(
                validate_doi(
                    target,
                    email=email,
                    semantic=semantic,
                    use_cache=use_cache,
                )
            )
        except Exception as exc:
            errors.append({"doi": target, "error": str(exc)})

    return {
        "platform": "CrossRef",
        "results": results,
        "errors": errors,
        "total_validated": len(results),
        "total_errors": len(errors),
    }


def _handle_research_expand(arguments: dict[str, Any]) -> dict[str, Any]:
    dois = _optional_str_list(arguments, "dois")
    if not dois or not any(d.strip() for d in dois):
        raise ValueError("'dois' must be a non-empty list of DOI strings.")
    direction = _optional_str(arguments, "direction") or "both"
    if direction not in ("forward", "backward", "both"):
        raise ValueError("'direction' must be one of 'forward', 'backward', or 'both'.")
    per_page = _optional_int(arguments, "per_page", default=20)
    year_from = _optional_int(arguments, "year_from", default=None)
    email = _optional_str(arguments, "email")
    use_cache = _optional_bool(arguments, "use_cache", default=True)
    assert per_page is not None

    return expand_dois(
        dois=dois,
        direction=direction,
        per_page=per_page,
        year_from=year_from,
        email=email,
        use_cache=use_cache,
    )


def _handle_research_open_access(arguments: dict[str, Any]) -> dict[str, Any]:
    doi = _require_non_empty_str(arguments, "doi")
    email = _optional_str(arguments, "email")
    use_cache = _optional_bool(arguments, "use_cache", default=True)
    return lookup_open_access(raw_doi=doi, email=email, use_cache=use_cache)


def _handle_research_audit_draft(arguments: dict[str, Any]) -> dict[str, Any]:
    text = arguments.get("text")
    if not isinstance(text, str):
        raise ValueError("'text' is required and must be a string.")
    memory_path = _optional_str(arguments, "memory_path")
    memory = load_memory(memory_path) if memory_path else None
    verify_online = _optional_bool(arguments, "verify_online", default=False)
    semantic = _optional_bool(arguments, "semantic", default=False)
    email = _optional_str(arguments, "email")
    use_cache = _optional_bool(arguments, "use_cache", default=True)

    return audit_draft(
        text=text,
        memory=memory,
        verify_online=verify_online,
        email=email,
        semantic=semantic,
        use_cache=use_cache,
    )


def _handle_thesis_memory_manage(arguments: dict[str, Any]) -> dict[str, Any]:
    action = _require_non_empty_str(arguments, "action").lower()
    path = _require_non_empty_str(arguments, "path")

    if action == "init":
        topic = _require_non_empty_str(arguments, "topic")
        overwrite = _optional_bool(arguments, "overwrite", default=False)
        return init_memory(path=path, topic=topic, overwrite=overwrite)

    if action == "add":
        papers = arguments.get("papers")
        if not isinstance(papers, list) or not all(isinstance(p, dict) for p in papers):
            raise ValueError("'papers' must be a list of paper objects for action='add'.")
        return add_papers(path=path, papers=papers)

    if action == "decide":
        identifier = _require_non_empty_str(arguments, "identifier")
        decision = _require_non_empty_str(arguments, "decision")
        notes = _optional_str(arguments, "notes")
        return set_decision(path=path, identifier=identifier, decision=decision, notes=notes)

    if action == "annotate":
        identifier = _require_non_empty_str(arguments, "identifier")
        return annotate_paper(
            path=path,
            identifier=identifier,
            claims=_optional_str_list(arguments, "claims"),
            methods=_optional_str_list(arguments, "methods"),
            limitations=_optional_str_list(arguments, "limitations"),
            venue=_optional_str(arguments, "venue"),
            notes=_optional_str(arguments, "notes"),
            decision=_optional_str(arguments, "decision"),
        )

    if action == "meta":
        keywords = _optional_str_list(arguments, "keywords")
        authors = _optional_str_list(arguments, "authors")
        open_questions = _optional_str_list(arguments, "open_questions")
        return add_metadata(
            path=path,
            keywords=keywords,
            authors=authors,
            open_questions=open_questions,
        )

    if action == "status":
        memory = load_memory(path)
        return get_summary(memory)

    raise ValueError(
        f"Unsupported action {action!r}; expected one of: init, add, decide, annotate, meta, status."
    )


def _handle_thesis_export(arguments: dict[str, Any]) -> str:
    fmt = _optional_str(arguments, "format") or "bibtex"
    only_accepted = _optional_bool(arguments, "only_accepted", default=False)
    data = arguments.get("data")
    input_path = _optional_str(arguments, "input_path")

    payload: dict[str, Any]
    if data is not None:
        if not isinstance(data, dict):
            raise ValueError("'data' must be a JSON object.")
        payload = data
    elif input_path is not None:
        raw_text = Path(input_path).read_text(encoding="utf-8")
        loaded = json.loads(raw_text)
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected a JSON object in {input_path}.")
        payload = loaded
    else:
        raise ValueError("Either 'input_path' or 'data' must be provided.")

    return export_papers(payload, fmt=fmt, only_accepted=only_accepted)


def _handle_research_read_paper(arguments: dict[str, Any]) -> dict[str, Any]:
    arxiv_id = _optional_str(arguments, "arxiv_id")
    openreview_id = _optional_str(arguments, "openreview_id")
    title = _optional_str(arguments, "title")
    include_reviews = _optional_bool(arguments, "include_reviews", default=False)
    include_hf = _optional_bool(arguments, "include_hf", default=True)
    use_cache = _optional_bool(arguments, "use_cache", default=True)
    if not arxiv_id and not openreview_id and not title:
        raise ValueError("Provide 'arxiv_id', 'openreview_id', and/or 'title'.")
    if not arxiv_id:
        return fetch_openreview_reviews(forum_id=openreview_id, title=title, use_cache=use_cache)
    max_chars = _optional_int(arguments, "max_chars", default=30000) or 30000
    result = fetch_arxiv_paper_text(arxiv_id, max_chars=max_chars, use_cache=use_cache)
    if include_hf:
        try:
            hf_info = fetch_huggingface_paper(arxiv_id, use_cache=use_cache)
            result["huggingface"] = {
                "url": hf_info.get("url"),
                "upvotes": hf_info.get("upvotes"),
                "github_repo": hf_info.get("github_repo"),
                "github_stars": hf_info.get("github_stars"),
                "ai_summary": hf_info.get("ai_summary"),
                "linked_datasets": hf_info.get("linked_datasets") or [],
                "linked_models": hf_info.get("linked_models") or [],
            }
        except Exception:
            pass
    if openreview_id or include_reviews:
        review_title = title or result.get("title")
        try:
            result["openreview"] = fetch_openreview_reviews(
                forum_id=openreview_id,
                title=review_title,
                use_cache=use_cache,
            )
        except Exception as exc:
            result["openreview_error"] = str(exc)
    return result


def _handle_research_search_datasets(arguments: dict[str, Any]) -> dict[str, Any]:
    dataset_id = _optional_str(arguments, "dataset_id")
    use_cache = _optional_bool(arguments, "use_cache", default=True)
    if dataset_id:
        return fetch_huggingface_dataset(dataset_id=dataset_id, use_cache=use_cache)
    query = _require_non_empty_str(arguments, "query")
    limit = _optional_int(arguments, "limit", default=10) or 10
    sort = _optional_str(arguments, "sort") or "downloads"
    return search_huggingface_datasets(query=query, limit=limit, sort=sort, use_cache=use_cache)


_TOOL_HANDLERS = {
    "research_search": _handle_research_search,
    "research_validate": _handle_research_validate,
    "research_expand": _handle_research_expand,
    "research_open_access": _handle_research_open_access,
    "research_audit_draft": _handle_research_audit_draft,
    "thesis_memory_manage": _handle_thesis_memory_manage,
    "thesis_export": _handle_thesis_export,
    "research_read_paper": _handle_research_read_paper,
    "research_search_datasets": _handle_research_search_datasets,
}


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool call and return an MCP content payload."""
    if not isinstance(arguments, dict):
        return {
            "content": [{"type": "text", "text": "Error: Tool arguments must be an object."}],
            "isError": True,
        }

    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return {
            "content": [{"type": "text", "text": f"Error: Unknown tool {name!r}."}],
            "isError": True,
        }

    try:
        result = handler(arguments)
        text = (
            result
            if isinstance(result, str)
            else json.dumps(result, indent=2, ensure_ascii=False)
        )
        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }
    except Exception as exc:
        print(f"MCP tool {name!r} failed: {exc}", file=sys.stderr)
        return {
            "content": [{"type": "text", "text": f"Error: {exc}"}],
            "isError": True,
        }


def _result_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def handle_request(request: dict[str, Any]) -> dict[str, Any] | None:
    """Handle a single decoded JSON-RPC 2.0 MCP request or notification."""
    if not isinstance(request, dict):
        return _error_response(None, -32600, "Invalid Request: expected JSON object.")

    req_id = request.get("id")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        return _error_response(req_id, -32600, "Invalid Request: missing method.")

    if "id" not in request or method == "notifications/initialized":
        return None

    params = request.get("params")

    if method == "initialize":
        if params is not None and not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object.")
        return _result_response(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "ping":
        if params is not None and not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object.")
        return _result_response(req_id, {})

    if method == "tools/list":
        if params is not None and not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object.")
        return _result_response(req_id, {"tools": TOOLS})

    if method == "tools/call":
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: expected object.")
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _error_response(req_id, -32602, "Invalid params: 'name' must be a non-empty string.")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            return _error_response(req_id, -32602, "Invalid params: 'arguments' must be an object.")
        return _result_response(req_id, call_tool(tool_name, arguments))

    return _error_response(req_id, -32601, f"Method not found: {method}")


def _write_jsonrpc(out_stream: TextIO, payload: dict[str, Any]) -> None:
    out_stream.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
    out_stream.flush()


def serve_stdio(stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """Run the MCP JSON-RPC 2.0 server over newline-delimited stdio."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    if stdin is None and hasattr(in_stream, "reconfigure"):
        try:
            in_stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    if stdout is None and hasattr(out_stream, "reconfigure"):
        try:
            out_stream.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[attr-defined]
        except Exception:
            pass

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            print(f"JSON parse error on stdin: {exc}", file=sys.stderr)
            _write_jsonrpc(out_stream, _error_response(None, -32700, f"Parse error: {exc}"))
            continue

        response = handle_request(payload)
        if response is not None:
            _write_jsonrpc(out_stream, response)


def main() -> None:
    """Entry point for running the ResearchPilot MCP stdio server."""
    serve_stdio()


if __name__ == "__main__":
    main()
