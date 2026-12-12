"""Draft citation auditor for Markdown, LaTeX, and plain text drafts."""
from __future__ import annotations

import re
from typing import Any

from researchpilot.common import (
    clean_arxiv_id,
    clean_doi,
    default_email,
    extract_arxiv_id_from_doi,
    utc_now_iso,
)

# Allow balanced internal parentheses in DOIs (e.g. Elsevier PII DOIs like 10.1016/S0140-6736(97)11096-0)
# while excluding Markdown code/table/emphasis delimiters (`, |, *, <, >).
_DOI_RE = re.compile(
    r"10\.\d{4,9}/(?:[^\s\]\)>}<,|*`\"'()]|\([^\s()`]*\))+",
    re.IGNORECASE,
)
_ARXIV_ID_RE = re.compile(
    r"(?:arXiv:|https?://arxiv\.org/(?:abs|pdf|html)/)(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)",
    re.IGNORECASE,
)
_LATEX_CITE_RE = re.compile(r"\\cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^}]+)\}")
_NARRATIVE_CITE_RE = re.compile(
    r"\b([A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’\-]+(?:\s+(?:et\s+al\.?|(?:&|and)\s+[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ'’\-]+))?)\s*\(((?:1[5-9]\d{2}|20\d{2})[a-z]?)\)"
)
_PAREN_GROUP_RE = re.compile(r"\(([^()]*\b(?:1[5-9]\d{2}|20\d{2})\b[^()]*)\)")
_LEADING_PREFIX_RE = re.compile(
    r"^(?:e\.g\.|i\.e\.|see\s+also|see|cf\.|compare|for\s+example)\s*,?\s*",
    re.IGNORECASE,
)
_CITE_SEGMENT_RE = re.compile(
    r"^(?P<author>[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’\-.\s&]+?)\s*,?\s*"
    r"(?P<year>(?:1[5-9]\d{2}|20\d{2}))[a-z]?"
    r"(?:\s*[:,]\s*(?:pp?\.\s*)?\d+(?:[-–]\d+)?)?$"
)
_ET_AL_RE = re.compile(r"\s+et\s+al\.?$", re.IGNORECASE)


def extract_dois(text: str) -> list[str]:
    """Extract unique cleaned DOIs from text, preserving balanced parentheses and order."""
    seen: set[str] = set()
    results: list[str] = []
    for match in _DOI_RE.finditer(text or ""):
        raw = match.group(0).rstrip(".,;:]}'\"`*|")
        cleaned = clean_doi(raw)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            results.append(cleaned)
    return results


def extract_arxiv_ids(text: str) -> list[str]:
    """Extract unique canonical base arXiv IDs (arXiv:..., arxiv.org/abs/..., or arXiv DOIs)."""
    seen: set[str] = set()
    results: list[str] = []
    for match in _ARXIV_ID_RE.finditer(text or ""):
        base = clean_arxiv_id(match.group(1), strip_version=True)
        if base and base.lower() not in seen:
            seen.add(base.lower())
            results.append(base)
    return results


def extract_latex_cite_keys(text: str) -> list[str]:
    """Extract unique citation keys from LaTeX \\cite{...}, \\citep{...}, \\citet{...} commands."""
    seen: set[str] = set()
    keys: list[str] = []
    for match in _LATEX_CITE_RE.finditer(text or ""):
        for key in match.group(1).split(","):
            cleaned = key.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return keys


def _normalize_author_label(raw_author: str) -> str:
    author = re.sub(r"\s+", " ", raw_author).strip(" ,;")
    author = _ET_AL_RE.sub("", author).strip(" ,;")
    return author


def extract_author_year_citations(text: str) -> list[dict[str, Any]]:
    """Extract unique parenthetical and narrative author-year citations from text."""
    seen: set[tuple[str, int]] = set()
    citations: list[dict[str, Any]] = []

    for group_match in _PAREN_GROUP_RE.finditer(text or ""):
        group_body = group_match.group(1)
        for segment in group_body.split(";"):
            seg = _LEADING_PREFIX_RE.sub("", segment.strip()).strip()
            if not seg or "=" in seg:
                continue
            seg_match = _CITE_SEGMENT_RE.match(seg)
            if not seg_match:
                continue

            raw_author = seg_match.group("author")
            author = _normalize_author_label(raw_author)
            if not author or not any(ch.isupper() for ch in author):
                continue
            # Filter out non-citation parentheticals like "(Section 2, 2020)" or "(Figure 1, 2021)"
            if re.search(r"\d", author):
                continue

            year = int(seg_match.group("year"))
            dedup_key = (author.lower(), year)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            citations.append(
                {
                    "raw": seg,
                    "author": author,
                    "year": year,
                }
            )

    # Also capture narrative citations like "Patil et al. (2024)" or "Schick & Schütze (2023)"
    for n_match in _NARRATIVE_CITE_RE.finditer(text or ""):
        raw_author = n_match.group(1)
        year_str = re.sub(r"[a-z]$", "", n_match.group(2))
        author = _normalize_author_label(raw_author)
        if not author or re.search(r"\d", author):
            continue
        if author.lower() in {
            "in", "since", "until", "from", "between", "after", "before",
            "during", "section", "figure", "table", "chapter", "january",
            "february", "march", "april", "may", "june", "july", "august",
            "september", "october", "november", "december",
        }:
            continue
        year = int(year_str)
        dedup_key = (author.lower(), year)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        citations.append(
            {
                "raw": f"{raw_author} ({n_match.group(2)})",
                "author": author,
                "year": year,
            }
        )

    return citations


def _surname_tokens(author_str: str) -> set[str]:
    cleaned = author_str.strip()
    if not cleaned:
        return set()
    tokens: set[str] = set()
    if "," in cleaned:
        first_part = cleaned.split(",", 1)[0].strip()
        if first_part:
            tokens.add(first_part.lower())
    parts = re.split(r"\s+", cleaned)
    if parts:
        tokens.add(parts[-1].strip(".,").lower())
    return {t for t in tokens if len(t) > 1}


def _citation_lead_surnames(cite_author: str) -> list[str]:
    parts = re.split(r"\s*(?:&|\band\b)\s*", cite_author, flags=re.IGNORECASE)
    surnames: list[str] = []
    for part in parts:
        part = part.strip(" ,.")
        if not part:
            continue
        words = part.split()
        if words:
            surnames.append(words[-1].strip(".,").lower())
    return surnames


def _iter_memory_buckets(memory: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for status, bucket in (
        ("accepted", "accepted_papers"),
        ("maybe", "maybe_papers"),
        ("rejected", "rejected_papers"),
    ):
        for paper in memory.get(bucket) or []:
            entries.append((status, paper))
    return entries


def _match_doi_in_memory(
    doi: str,
    memory_entries: list[tuple[str, dict[str, Any]]],
) -> tuple[str | None, dict[str, Any] | None]:
    target = doi.lower()
    target_arxiv = extract_arxiv_id_from_doi(doi)
    for status, paper in memory_entries:
        p_doi = clean_doi(paper.get("doi"))
        if p_doi and p_doi.lower() == target:
            return status, paper
        if target_arxiv:
            p_arxiv = clean_arxiv_id(paper.get("arxiv_id"), strip_version=True)
            if p_arxiv and p_arxiv.lower() == target_arxiv.lower():
                return status, paper
    return None, None


def _match_arxiv_in_memory(
    arxiv_id: str,
    memory_entries: list[tuple[str, dict[str, Any]]],
) -> tuple[str | None, dict[str, Any] | None]:
    target = (clean_arxiv_id(arxiv_id, strip_version=True) or "").lower()
    if not target:
        return None, None
    synth_doi = f"10.48550/arxiv.{target}"
    for status, paper in memory_entries:
        p_arxiv = clean_arxiv_id(paper.get("arxiv_id"), strip_version=True)
        if p_arxiv and p_arxiv.lower() == target:
            return status, paper
        p_doi = clean_doi(paper.get("doi"))
        if p_doi and p_doi.lower() == synth_doi:
            return status, paper
    return None, None


def _match_citation_in_memory(
    cite: dict[str, Any],
    memory_entries: list[tuple[str, dict[str, Any]]],
) -> tuple[str | None, dict[str, Any] | None]:
    cite_year = cite.get("year")
    surnames = _citation_lead_surnames(cite.get("author", ""))
    if not surnames or cite_year is None:
        return None, None
    lead_surname = surnames[0]

    fallback_match: tuple[str, dict[str, Any]] | None = None
    for status, paper in memory_entries:
        if paper.get("year") != cite_year:
            continue
        paper_authors = [pa for pa in (paper.get("authors") or []) if isinstance(pa, str)]
        if not paper_authors:
            continue
        all_surnames: set[str] = set()
        for pa in paper_authors:
            all_surnames.update(_surname_tokens(pa))
        # Every listed surname in multi-author citations (e.g. "Sweller & Chandler") must appear
        if not all(s in all_surnames for s in surnames):
            continue
        first_author_surnames = _surname_tokens(paper_authors[0])
        if lead_surname in first_author_surnames:
            return status, paper
        if fallback_match is None:
            fallback_match = (status, paper)

    return fallback_match if fallback_match is not None else (None, None)


def _extract_citation_count(validation_result: dict[str, Any]) -> int | None:
    """Return total citation count from CrossRef/OpenAlex metadata (not conflated with influential count)."""
    paper = validation_result.get("paper") or {}
    cit_status = paper.get("citation_status") or {}
    if cit_status.get("counts_available"):
        counts = [
            cit_status.get(k)
            for k in ("supporting", "contrasting", "mentioning")
            if isinstance(cit_status.get(k), int)
        ]
        if counts:
            return sum(counts)

    crossref_meta = validation_result.get("crossref_metadata") or {}
    influential = crossref_meta.get("influential_citations")
    if isinstance(influential, int):
        return influential
    return None


def audit_draft(
    text: str,
    memory: dict[str, Any] | None = None,
    verify_online: bool = False,
    email: str | None = None,
    semantic: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Audit extracted DOIs, arXiv IDs, and author-year citations against thesis memory and optionally online."""
    dois_found = extract_dois(text)
    arxiv_ids_found = extract_arxiv_ids(text)
    author_year_found = extract_author_year_citations(text)
    latex_keys_found = extract_latex_cite_keys(text)
    memory_entries = _iter_memory_buckets(memory) if memory is not None else []

    doi_checks: list[dict[str, Any]] = []
    arxiv_checks: list[dict[str, Any]] = []
    citation_checks: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []

    resolved_email = default_email(email)
    validate_fn = None
    if verify_online:
        from researchpilot.sources.crossref import validate_doi as validate_fn

    retracted_count = 0
    high_risk_count = 0
    untracked_count = 0

    for doi in dois_found:
        check: dict[str, Any] = {
            "doi": doi,
            "in_memory": False,
            "memory_status": None,
            "matched_title": None,
        }

        if memory is not None:
            status, matched_paper = _match_doi_in_memory(doi, memory_entries)
            if status and matched_paper is not None:
                check["in_memory"] = True
                check["memory_status"] = status
                check["matched_title"] = matched_paper.get("title")
                if status == "rejected":
                    flags.append(
                        {
                            "type": "rejected_in_memory",
                            "severity": "high",
                            "target": doi,
                            "message": f"DOI {doi} is marked as rejected in thesis memory.",
                        }
                    )
            else:
                check["memory_status"] = "untracked"
                untracked_count += 1
                flags.append(
                    {
                        "type": "untracked_in_memory",
                        "severity": "warning",
                        "target": doi,
                        "message": f"DOI {doi} is not tracked in thesis memory.",
                    }
                )

        if verify_online and validate_fn is not None:
            try:
                res = validate_fn(
                    doi,
                    email=resolved_email,
                    semantic=semantic,
                    use_cache=use_cache,
                )
                crossref_meta = res.get("crossref_metadata") or {}
                cit_ctx = res.get("citation_context") or {}
                retracted = bool(crossref_meta.get("retracted", False))
                risk_level = str(cit_ctx.get("risk_level") or "unknown")
                citation_count = _extract_citation_count(res)
                influential_citations = crossref_meta.get("influential_citations")

                check.update(
                    {
                        "verified": True,
                        "retracted": retracted,
                        "risk_level": risk_level,
                        "citation_count": citation_count,
                        "influential_citations": influential_citations,
                        "error": None,
                    }
                )
                if retracted:
                    retracted_count += 1
                    flags.append(
                        {
                            "type": "retracted_doi",
                            "severity": "high",
                            "target": doi,
                            "message": f"DOI {doi} is flagged as retracted.",
                        }
                    )
                if risk_level == "high":
                    high_risk_count += 1
                    flags.append(
                        {
                            "type": "high_risk_doi",
                            "severity": "high",
                            "target": doi,
                            "message": f"DOI {doi} has high citation risk.",
                        }
                    )
            except Exception as exc:
                check.update(
                    {
                        "verified": False,
                        "retracted": False,
                        "risk_level": "unknown",
                        "citation_count": None,
                        "influential_citations": None,
                        "error": str(exc),
                    }
                )
                flags.append(
                    {
                        "type": "doi_verification_failed",
                        "severity": "warning",
                        "target": doi,
                        "message": f"Online verification failed for {doi}: {exc}",
                    }
                )

        doi_checks.append(check)

    # Check explicit arXiv IDs (arXiv:XXXX.XXXXX or arxiv.org/abs/...)
    doi_arxiv_bases = {
        b.lower()
        for d in dois_found
        if (b := extract_arxiv_id_from_doi(d))
    }
    for aid in arxiv_ids_found:
        if aid.lower() in doi_arxiv_bases:
            continue
        a_check: dict[str, Any] = {
            "arxiv_id": aid,
            "in_memory": False,
            "memory_status": None,
            "matched_title": None,
        }
        if memory is not None:
            status, matched_paper = _match_arxiv_in_memory(aid, memory_entries)
            if status and matched_paper is not None:
                a_check["in_memory"] = True
                a_check["memory_status"] = status
                a_check["matched_title"] = matched_paper.get("title")
                if status == "rejected":
                    flags.append(
                        {
                            "type": "rejected_in_memory",
                            "severity": "high",
                            "target": f"arXiv:{aid}",
                            "message": f"arXiv:{aid} is marked as rejected in thesis memory.",
                        }
                    )
            else:
                a_check["memory_status"] = "untracked"
                untracked_count += 1
                flags.append(
                    {
                        "type": "untracked_in_memory",
                        "severity": "warning",
                        "target": f"arXiv:{aid}",
                        "message": f"arXiv:{aid} is not tracked in thesis memory.",
                    }
                )
        if verify_online and validate_fn is not None:
            synth_doi = f"10.48550/arXiv.{aid}"
            try:
                res = validate_fn(
                    synth_doi,
                    email=resolved_email,
                    semantic=semantic,
                    use_cache=use_cache,
                )
                crossref_meta = res.get("crossref_metadata") or {}
                cit_ctx = res.get("citation_context") or {}
                retracted = bool(crossref_meta.get("retracted", False))
                a_check.update(
                    {
                        "verified": True,
                        "retracted": retracted,
                        "risk_level": str(cit_ctx.get("risk_level") or "unknown"),
                        "citation_count": _extract_citation_count(res),
                        "error": None,
                    }
                )
                if retracted:
                    retracted_count += 1
                    flags.append(
                        {
                            "type": "retracted_doi",
                            "severity": "high",
                            "target": f"arXiv:{aid}",
                            "message": f"arXiv:{aid} is flagged as retracted.",
                        }
                    )
            except Exception as exc:
                a_check.update({"verified": False, "error": str(exc)})
        arxiv_checks.append(a_check)

    for cite in author_year_found:
        c_check: dict[str, Any] = {
            "raw": cite["raw"],
            "author": cite["author"],
            "year": cite["year"],
            "in_memory": False,
            "memory_status": None,
            "matched_title": None,
        }
        if memory is not None:
            status, matched_paper = _match_citation_in_memory(cite, memory_entries)
            if status and matched_paper is not None:
                c_check["in_memory"] = True
                c_check["memory_status"] = status
                c_check["matched_title"] = matched_paper.get("title")
                if status == "rejected":
                    flags.append(
                        {
                            "type": "rejected_in_memory",
                            "severity": "high",
                            "target": cite["raw"],
                            "message": f"Citation ({cite['raw']}) matches a rejected paper in thesis memory.",
                        }
                    )
            else:
                c_check["memory_status"] = "untracked"
                untracked_count += 1
                flags.append(
                    {
                        "type": "untracked_in_memory",
                        "severity": "warning",
                        "target": cite["raw"],
                        "message": f"Citation ({cite['raw']}) is not tracked in thesis memory.",
                    }
                )
        citation_checks.append(c_check)

    return {
        "audited_at": utc_now_iso(),
        "dois_found": dois_found,
        "arxiv_ids_found": arxiv_ids_found,
        "author_year_found": author_year_found,
        "latex_keys_found": latex_keys_found,
        "doi_checks": doi_checks,
        "arxiv_checks": arxiv_checks,
        "citation_checks": citation_checks,
        "flags": flags,
        "summary": {
            "total_dois": len(dois_found),
            "total_arxiv_ids": len(arxiv_ids_found),
            "total_author_year": len(author_year_found),
            "retracted_count": retracted_count,
            "high_risk_count": high_risk_count,
            "untracked_count": untracked_count,
        },
    }
