"""CrossRef, OpenAlex/DataCite fallback, and Semantic Scholar DOI validation connector (stdlib only)."""
from __future__ import annotations

import datetime
import sys
import urllib.error
import urllib.parse
from typing import Any, Callable

from researchpilot.common import (
    clean_doi,
    default_email,
    fetch_json,
    openalex_api_key,
    s2_api_key,
)

CROSSREF_BASE = "https://api.crossref.org/works"
OPENALEX_BASE = "https://api.openalex.org/works"
DATACITE_BASE = "https://api.datacite.org/dois"
S2_BASE = "https://api.semanticscholar.org/graph/v1/paper"

_RETRACTION_TYPES = {"retraction", "retracted", "withdrawal", "withdrawn"}


def _is_retracted_crossref(msg: dict[str, Any]) -> bool:
    """Detect retraction across CrossRef updated-by (Retraction Watch + publishers), update-to, and relation."""
    for field in ("updated-by", "update-to"):
        for update in msg.get(field) or []:
            if not isinstance(update, dict):
                continue
            u_type = str(update.get("type") or update.get("update-type") or "").strip().lower()
            u_label = str(update.get("label") or "").strip().lower()
            if u_type in _RETRACTION_TYPES or "retract" in u_type or "retract" in u_label:
                return True

    relation = msg.get("relation") or {}
    if isinstance(relation, dict):
        if relation.get("is-retracted-by"):
            return True
    return False


def assign_risk(
    citation_count: int | None,
    retracted: bool,
    influential: int | None,
    year: int | None,
) -> str:
    """Assign citation risk level (low, moderate, high, or unknown)."""
    if retracted:
        return "high"
    if citation_count is None:
        return "unknown"
    current_year = datetime.date.today().year
    age = current_year - (year or current_year)
    if citation_count == 0 and age >= 3:
        return "high"
    if citation_count == 0 and age <= 2:
        return "unknown"
    if influential is not None and influential >= 5:
        return "low"
    if citation_count >= 20:
        return "low"
    if citation_count >= 5:
        return "moderate"
    return "moderate"


def _fetch_s2_influential(
    doi: str,
    use_cache: bool,
    fetch: Callable[..., Any],
) -> int | None:
    try:
        s2_url = f"{S2_BASE}/DOI:{urllib.parse.quote(doi, safe='')}?fields=influentialCitationCount"
        key = s2_api_key()
        if key and fetch is fetch_json:
            s2_data = fetch(s2_url, headers={"x-api-key": key}, use_cache=use_cache)
        else:
            s2_data = fetch(s2_url, use_cache=use_cache)
        return s2_data.get("influentialCitationCount") if isinstance(s2_data, dict) else None
    except Exception as exc:
        print(f"Warning: Semantic Scholar lookup failed for {doi}: {exc}", file=sys.stderr)
        return None


def _validate_via_openalex_or_datacite(
    doi: str,
    email: str | None,
    semantic: bool,
    use_cache: bool,
    fetch: Callable[..., Any],
) -> dict[str, Any] | None:
    """Fallback validation for non-CrossRef DOIs (e.g. DataCite arXiv 10.48550/arXiv.*, Zenodo, HF)."""
    oa_params: dict[str, str] = {
        "select": "id,doi,title,authorships,publication_year,cited_by_count,is_retracted,primary_location,type"
    }
    if email:
        oa_params["mailto"] = email
    oa_key = openalex_api_key()
    if oa_key:
        oa_params["api_key"] = oa_key
    oa_url = f"{OPENALEX_BASE}/https://doi.org/{urllib.parse.quote(doi, safe='')}?{urllib.parse.urlencode(oa_params)}"

    try:
        item = fetch(oa_url, use_cache=use_cache)
        if isinstance(item, dict) and item.get("id"):
            authors = [
                a["author"]["display_name"]
                for a in (item.get("authorships") or [])
                if isinstance(a, dict) and (a.get("author") or {}).get("display_name")
            ]
            year = item.get("publication_year")
            citation_count = item.get("cited_by_count")
            retracted = bool(item.get("is_retracted", False))
            source_obj = ((item.get("primary_location") or {}).get("source") or {})
            journal = source_obj.get("display_name")
            publisher = source_obj.get("host_organization_name")
            influential = _fetch_s2_influential(doi, use_cache, fetch) if semantic else None
            risk = assign_risk(citation_count, retracted, influential, year)
            return {
                "platform": "CrossRef",
                "paper": {
                    "title": item.get("title") or "Untitled",
                    "authors": authors,
                    "year": year,
                    "doi": doi,
                    "url": f"https://doi.org/{doi}",
                    "verified_via": "OpenAlex",
                    "cited_by_count": citation_count,
                    "citation_status": {
                        "counts_available": citation_count is not None,
                        "supporting": None,
                        "contrasting": None,
                        "mentioning": citation_count,
                    },
                    "decision": "reject" if retracted else "maybe",
                    "notes": "retracted — do not cite" if retracted else "",
                },
                "crossref_metadata": {
                    "publisher": publisher,
                    "journal": journal,
                    "license": None,
                    "retracted": retracted,
                    "influential_citations": influential,
                },
                "citation_context": {
                    "risk_level": risk,
                    "recommended_use": (
                        "do not cite — retracted"
                        if retracted
                        else "cite as background"
                        if risk == "low"
                        else "verify before citing"
                    ),
                    "note": "DOI not registered in CrossRef (e.g., DataCite/arXiv); verified via OpenAlex.",
                },
            }
    except Exception:
        pass

    dc_url = f"{DATACITE_BASE}/{urllib.parse.quote(doi, safe='')}"
    try:
        dc_data = fetch(dc_url, use_cache=use_cache)
        attrs = (dc_data.get("data") or {}).get("attributes") if isinstance(dc_data, dict) else None
        if isinstance(attrs, dict):
            titles = attrs.get("titles") or []
            title = (titles[0].get("title") if titles and isinstance(titles[0], dict) else None) or "Untitled"
            authors = [
                c.get("name")
                for c in (attrs.get("creators") or [])
                if isinstance(c, dict) and c.get("name")
            ]
            year = attrs.get("publicationYear")
            citation_count = attrs.get("citationCount")
            influential = _fetch_s2_influential(doi, use_cache, fetch) if semantic else None
            risk = assign_risk(citation_count, False, influential, year)
            return {
                "platform": "CrossRef",
                "paper": {
                    "title": title,
                    "authors": authors,
                    "year": year,
                    "doi": doi,
                    "url": f"https://doi.org/{doi}",
                    "verified_via": "DataCite",
                    "citation_status": {
                        "counts_available": citation_count is not None,
                        "supporting": None,
                        "contrasting": None,
                        "mentioning": citation_count,
                    },
                    "decision": "maybe",
                    "notes": "",
                },
                "crossref_metadata": {
                    "publisher": attrs.get("publisher"),
                    "journal": None,
                    "license": None,
                    "retracted": False,
                    "influential_citations": influential,
                },
                "citation_context": {
                    "risk_level": risk,
                    "recommended_use": "cite as background" if risk == "low" else "verify before citing",
                    "note": "DOI not registered in CrossRef; verified via DataCite.",
                },
            }
    except Exception:
        pass

    return None


def validate_doi(
    raw_doi: str,
    email: str | None = None,
    semantic: bool = False,
    use_cache: bool = True,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate a DOI via CrossRef (with OpenAlex/DataCite fallback for non-CrossRef DOIs) and optionally Semantic Scholar."""
    doi = clean_doi(raw_doi)
    if not doi:
        raise ValueError("Invalid or empty DOI.")

    resolved_email = default_email(email)
    cr_url = f"{CROSSREF_BASE}/{urllib.parse.quote(doi, safe='')}"
    if resolved_email:
        cr_url += f"?mailto={urllib.parse.quote(resolved_email)}"

    fetch = fetcher or fetch_json
    try:
        cr_data = fetch(cr_url, use_cache=use_cache)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fallback = _validate_via_openalex_or_datacite(
                doi, resolved_email, semantic, use_cache, fetch
            )
            if fallback is not None:
                return fallback
        raise

    msg = cr_data.get("message", {})
    authors = [
        name
        for a in (msg.get("author") or [])
        if (name := " ".join(filter(None, [a.get("given"), a.get("family")])))
    ]
    issued = (msg.get("issued") or {}).get("date-parts", [[None]])[0]
    year = issued[0] if issued else None
    citation_count = msg.get("is-referenced-by-count")
    retracted = _is_retracted_crossref(msg)
    journal = (msg.get("container-title") or [""])[0] or None
    publisher = msg.get("publisher")
    license_url = ((msg.get("license") or [{}])[0].get("URL")) if msg.get("license") else None

    influential = _fetch_s2_influential(doi, use_cache, fetch) if semantic else None
    risk = assign_risk(citation_count, retracted, influential, year)

    return {
        "platform": "CrossRef",
        "paper": {
            "title": (msg.get("title") or [""])[0] or "Untitled",
            "authors": authors,
            "year": year,
            "doi": doi,
            "url": f"https://doi.org/{doi}",
            "citation_status": {
                "counts_available": citation_count is not None,
                "supporting": None,
                "contrasting": None,
                "mentioning": citation_count,
            },
            "decision": "reject" if retracted else "maybe",
            "notes": "retracted — do not cite" if retracted else "",
        },
        "crossref_metadata": {
            "publisher": publisher,
            "journal": journal,
            "license": license_url,
            "retracted": retracted,
            "influential_citations": influential,
        },
        "citation_context": {
            "risk_level": risk,
            "recommended_use": (
                "do not cite — retracted"
                if retracted
                else "cite as background"
                if risk == "low"
                else "verify before citing"
            ),
            "note": "CrossRef counts total citations only. Use thesis-scite-validate for supporting vs contrasting breakdown.",
        },
    }


def enrich_papers_json(
    data: dict[str, Any],
    email: str | None = None,
    semantic: bool = False,
    use_cache: bool = True,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enrich all papers with DOIs in a ResearchPilot evidence JSON payload."""
    resolved_email = default_email(email)
    for paper in data.get("papers", []):
        doi = clean_doi(paper.get("doi"))
        if not doi:
            continue
        try:
            res = validate_doi(
                doi,
                email=resolved_email,
                semantic=semantic,
                use_cache=use_cache,
                fetcher=fetcher,
            )
        except Exception as exc:
            print(f"Warning: CrossRef validation failed for {doi}: {exc}", file=sys.stderr)
            continue
        paper["citation_status"] = res["paper"]["citation_status"]
        paper["crossref_metadata"] = res["crossref_metadata"]
        paper["citation_context"] = res["citation_context"]
        if res["crossref_metadata"]["retracted"]:
            paper["decision"] = "reject"
            paper["notes"] = "retracted — do not cite"
    return data
