"""OpenReview API v2 forum search and peer-review fetcher for ML/AI venues (stdlib only)."""
from __future__ import annotations

import datetime
import os
import re
import urllib.error
import urllib.parse
from typing import Any, Callable

from researchpilot.common import fetch_json, normalize_title, utc_now_iso

OPENREVIEW_SEARCH_URL = "https://api2.openreview.net/notes/search"
OPENREVIEW_NOTES_URL = "https://api2.openreview.net/notes"
_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def _openreview_headers() -> dict[str, str] | None:
    """Return optional OpenReview Bearer auth headers if OPENREVIEW_TOKEN is set."""
    val = os.environ.get("OPENREVIEW_TOKEN", "").strip()
    if not val:
        return None
    if not val.lower().startswith("bearer "):
        val = f"Bearer {val}"
    return {"Authorization": val}


def _val(field: Any) -> Any:
    """Unwrap OpenReview API v2 ``{'value': ...}`` fields cleanly."""
    if isinstance(field, dict) and "value" in field:
        return field["value"]
    return field


def _first_val(content: dict[str, Any], *keys: str) -> Any:
    """Return the first non-empty unwrapped value among candidate OpenReview content keys."""
    for key in keys:
        if key in content:
            val = _val(content.get(key))
            if val is not None and val != "":
                return val
    return None


def _is_dblp_note(note: dict[str, Any]) -> bool:
    """Return True if a note is an unreviewed DBLP/CoRR bibliographic import stub."""
    invs = " ".join(str(x) for x in (note.get("invitations") or []))
    if "DBLP.org" in invs:
        return True
    content = note.get("content") or {}
    venueid = str(_val(content.get("venueid")) or "")
    venue = str(_val(content.get("venue")) or "")
    return "DBLP.org" in venueid or venue.strip().upper().startswith("CORR ")


def _extract_year(note: dict[str, Any], venue: str | None) -> int | None:
    if venue:
        m = _YEAR_RE.search(venue)
        if m:
            return int(m.group(1))
    for ts_key in ("pdate", "tcdate", "cdate"):
        ts = note.get(ts_key)
        if isinstance(ts, (int, float)) and ts > 0:
            try:
                return datetime.datetime.fromtimestamp(ts / 1000.0, tz=datetime.timezone.utc).year
            except (OverflowError, OSError, ValueError):
                pass
    return None


def _title_similarity(title_a: str, title_b: str) -> float:
    """Compute token Jaccard + prefix-containment similarity between normalized paper titles."""
    na = normalize_title(title_a)
    nb = normalize_title(title_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if (len(na) >= 16 and na in nb) or (len(nb) >= 16 and nb in na):
        return 0.92
    toks_a = {t for t in na.split() if len(t) >= 2}
    toks_b = {t for t in nb.split() if len(t) >= 2}
    if not toks_a or not toks_b:
        return 0.0
    return len(toks_a & toks_b) / len(toks_a | toks_b)


def normalize_openreview_note(note: dict[str, Any]) -> dict[str, Any]:
    """Normalize an OpenReview API v2 forum note into a ResearchPilot paper dict."""
    content = note.get("content") or {}
    forum_id = note.get("forum") or note.get("id")
    title = " ".join(str(_val(content.get("title")) or "Untitled").split())
    raw_authors = _val(content.get("authors")) or []
    authors = [str(a).strip() for a in raw_authors if isinstance(a, str) and a.strip()]
    abstract = _val(content.get("abstract"))
    abstract_str = " ".join(str(abstract).split()) if abstract else None
    venue = _val(content.get("venue")) or _val(content.get("venueid"))
    venue_str = str(venue).strip() if venue else None
    keywords = _val(content.get("keywords")) or []
    primary_area = _val(content.get("primary_area"))
    pdf_field = _val(content.get("pdf"))
    if isinstance(pdf_field, str) and pdf_field.startswith("/"):
        pdf_url = f"https://openreview.net{pdf_field}"
    elif isinstance(pdf_field, str) and pdf_field.startswith("http"):
        pdf_url = pdf_field
    elif forum_id:
        pdf_url = f"https://openreview.net/pdf?id={forum_id}"
    else:
        pdf_url = None

    year = _extract_year(note, venue_str)
    withdrawn = bool(venue_str and ("withdrawn" in venue_str.lower() or "desk rejected" in venue_str.lower()))
    is_dblp = _is_dblp_note(note)

    return {
        "title": title,
        "authors": authors,
        "year": year,
        "doi": None,
        "url": f"https://openreview.net/forum?id={forum_id}" if forum_id else None,
        "abstract": abstract_str,
        "claims": [],
        "methods": [],
        "limitations": [],
        "open_access_url": pdf_url,
        "openreview_id": forum_id,
        "venue": venue_str,
        "primary_area": str(primary_area) if primary_area else None,
        "keywords": [str(k) for k in keywords if k] if isinstance(keywords, list) else [],
        "is_dblp_import": is_dblp,
        "work_type": "conference-paper",
        "source": "OpenReview",
        "decision": "reject" if withdrawn else "maybe",
        "notes": f"OpenReview status: {venue_str}" if withdrawn else "",
    }


def _fetch_openreview_json(
    url: str,
    *,
    use_cache: bool,
    fetcher: Callable[..., Any] | None,
) -> Any:
    fetch = fetcher or fetch_json
    headers = _openreview_headers() if fetch is fetch_json else None
    if headers:
        return fetch(url, headers=headers, use_cache=use_cache)
    return fetch(url, use_cache=use_cache)


def search_openreview(
    query: str,
    year_from: int | None = None,
    max_results: int = 10,
    venue_group: str | None = None,
    prefer_reviewed: bool = True,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Search OpenReview API v2 forum submissions (ICLR, NeurIPS, ICML, COLM, TMLR, ACL ARR)."""
    clamped = max(1, min(int(max_results), 50))
    fetch_limit = min(50, max(clamped * 3, 20)) if (year_from or prefer_reviewed) else clamped
    params: dict[str, str] = {
        "term": query,
        "source": "forum",
        "limit": str(fetch_limit),
    }
    if venue_group and venue_group.strip():
        params["group"] = venue_group.strip()
    url = f"{OPENREVIEW_SEARCH_URL}?{urllib.parse.urlencode(params)}"
    data = _fetch_openreview_json(url, use_cache=use_cache, fetcher=fetcher)
    notes = data.get("notes") if isinstance(data, dict) else []

    reviewed: list[dict[str, Any]] = []
    dblp_stubs: list[dict[str, Any]] = []
    for note in notes or []:
        if not isinstance(note, dict):
            continue
        paper = normalize_openreview_note(note)
        if year_from is not None and paper.get("year") is not None and paper["year"] < year_from:
            continue
        if prefer_reviewed and paper.get("is_dblp_import"):
            dblp_stubs.append(paper)
        else:
            reviewed.append(paper)

    papers = (reviewed + dblp_stubs)[:clamped]

    return {
        "query": query,
        "platform": "OpenReview",
        "api_url": url,
        "searched_at": utc_now_iso(),
        "total_results": len(papers),
        "summary": None,
        "papers": papers,
        "gaps": [],
    }


def _classify_forum_notes(
    notes: list[dict[str, Any]],
    forum_id: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Split raw OpenReview forum notes into (submission, reviews, meta_reviews)."""
    submission: dict[str, Any] | None = None
    reviews: list[dict[str, Any]] = []
    meta_reviews: list[dict[str, Any]] = []

    for note in notes:
        if not isinstance(note, dict):
            continue
        invs = " ".join(str(x) for x in (note.get("invitations") or []))
        invs_l = invs.lower()
        content = note.get("content") or {}

        if note.get("id") == forum_id or ("/-/submission" in invs_l and note.get("replyto") is None):
            if submission is None:
                submission = normalize_openreview_note(note)
            continue

        if (
            "meta_review" in invs_l
            or "metareview" in invs_l
            or "/-/decision" in invs_l
            or "decision" in content
            or "metareview" in content
        ):
            meta_reviews.append(
                {
                    "id": note.get("id"),
                    "type": "meta_review",
                    "decision": _first_val(content, "decision", "recommendation"),
                    "metareview": _first_val(content, "metareview", "comment", "summary"),
                }
            )
            continue

        is_review = (
            "official_review" in invs_l
            or "/-/review" in invs_l
            or any(
                k in content
                for k in (
                    "rating",
                    "overall_assessment",
                    "weaknesses",
                    "strengths",
                    "limitations",
                    "summary_and_contributions",
                )
            )
        )
        if is_review:
            reviews.append(
                {
                    "id": note.get("id"),
                    "type": "official_review",
                    "rating": _first_val(content, "rating", "overall_assessment", "recommendation"),
                    "confidence": _first_val(content, "confidence"),
                    "soundness": _first_val(content, "soundness", "correctness"),
                    "presentation": _first_val(content, "presentation", "clarity"),
                    "contribution": _first_val(content, "contribution"),
                    "strengths": _first_val(content, "strengths"),
                    "weaknesses": _first_val(
                        content,
                        "weaknesses",
                        "opportunities_for_improvement",
                        "limitations",
                        "additional_feedback",
                    ),
                    "summary": _first_val(content, "summary", "summary_and_contributions", "review"),
                }
            )

    return submission, reviews, meta_reviews


def _clean_forum_id(forum_id: str | None) -> str:
    fid = (forum_id or "").strip()
    if "id=" in fid:
        parsed = urllib.parse.parse_qs(urllib.parse.urlparse(fid).query)
        fid = (parsed.get("id") or [fid])[0].strip()
    return fid


def _search_reviews_by_title(
    title: str,
    preferred_forum_id: str | None,
    *,
    use_cache: bool,
    fetcher: Callable[..., Any] | None,
) -> tuple[str | None, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Zero-auth fallback: locate peer reviews & meta-reviews via OpenReview v2 /notes/search."""
    seen_ids: set[str] = set()
    all_notes: list[dict[str, Any]] = []
    for source_kind in ("all", "reply"):
        params = {
            "term": title.strip(),
            "source": source_kind,
            "limit": "50",
        }
        url = f"{OPENREVIEW_SEARCH_URL}?{urllib.parse.urlencode(params)}"
        data = _fetch_openreview_json(url, use_cache=use_cache, fetcher=fetcher)
        for note in (data.get("notes") if isinstance(data, dict) else []) or []:
            if not isinstance(note, dict):
                continue
            nid = str(note.get("id") or "")
            if nid and nid in seen_ids:
                continue
            if nid:
                seen_ids.add(nid)
            all_notes.append(note)

    by_forum: dict[str, list[dict[str, Any]]] = {}
    for note in all_notes:
        fid = str(note.get("forum") or note.get("id") or "").strip()
        if fid:
            by_forum.setdefault(fid, []).append(note)

    if not by_forum:
        return preferred_forum_id, None, [], []

    # First check preferred_forum_id if it directly has reviews or meta-reviews
    if preferred_forum_id and preferred_forum_id in by_forum:
        sub, revs, metas = _classify_forum_notes(by_forum[preferred_forum_id], preferred_forum_id)
        if revs or metas:
            return preferred_forum_id, sub, revs, metas

    # Otherwise select the best-matching peer-reviewed conference forum for the title
    best_choice: tuple[tuple[int, float, int], str, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]] | None = None
    for fid, fnotes in by_forum.items():
        sub, revs, metas = _classify_forum_notes(fnotes, fid)
        if not revs and not metas:
            continue
        sub_title = (sub or {}).get("title") or ""
        sim = _title_similarity(title, sub_title) if sub_title else 0.0
        # If submission note wasn't returned in top 50, check whether forum matches preferred_forum_id
        # or if reviews quote the paper's key terms
        if not sub_title:
            if preferred_forum_id and fid == preferred_forum_id:
                sim = 1.0
            else:
                review_blob = " ".join(
                    str(r.get("summary") or "") + " " + str(r.get("strengths") or "")
                    for r in revs[:3]
                ).lower()
                title_toks = [t for t in normalize_title(title).split() if len(t) >= 4]
                if title_toks:
                    hit_ratio = sum(1 for t in title_toks if t in review_blob) / len(title_toks)
                    sim = round(hit_ratio * 0.85, 3)
        if sim < 0.55:
            continue
        is_non_dblp = 0 if (sub and sub.get("is_dblp_import")) else 1
        score = (is_non_dblp, round(sim, 3), len(revs) + len(metas))
        if best_choice is None or score > best_choice[0]:
            best_choice = (score, fid, sub, revs, metas)

    if best_choice is not None:
        _, fid, sub, revs, metas = best_choice
        return fid, sub, revs, metas

    if preferred_forum_id and preferred_forum_id in by_forum:
        sub, revs, metas = _classify_forum_notes(by_forum[preferred_forum_id], preferred_forum_id)
        return preferred_forum_id, sub, revs, metas

    return preferred_forum_id, None, [], []


def fetch_openreview_reviews(
    forum_id: str | None = None,
    title: str | None = None,
    use_cache: bool = True,
    fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch public peer reviews, ratings, strengths, weaknesses, and meta-reviews for an OpenReview forum.

    Tries ``api2.openreview.net/notes?forum=<id>`` first when ``forum_id`` is provided,
    and automatically falls back to OpenReview API v2 ``/notes/search`` (zero-auth)
    when the direct forum endpoint returns a bot challenge (HTTP 403/426) or when searching by ``title``.
    """
    fid = _clean_forum_id(forum_id)
    clean_title = (title or "").strip()
    if not fid and not clean_title:
        raise ValueError("Provide a non-empty OpenReview 'forum_id' and/or paper 'title'.")

    submission: dict[str, Any] | None = None
    reviews: list[dict[str, Any]] = []
    meta_reviews: list[dict[str, Any]] = []
    retrieval_mode = "forum_notes_api"
    warning: str | None = None
    challenge_blocked = False

    if fid:
        url = f"{OPENREVIEW_NOTES_URL}?{urllib.parse.urlencode({'forum': fid})}"
        try:
            data = _fetch_openreview_json(url, use_cache=use_cache, fetcher=fetcher)
            notes = data.get("notes") if isinstance(data, dict) else []
            submission, reviews, meta_reviews = _classify_forum_notes(notes or [], fid)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 426):
                challenge_blocked = True
                warning = (
                    f"OpenReview /notes?forum={fid} returned HTTP {exc.code} (bot challenge / auth required)."
                )
            else:
                raise

    need_search_fallback = (
        bool(clean_title)
        and (not fid or challenge_blocked or (not reviews and not meta_reviews))
    )
    if need_search_fallback:
        resolved_fid, fb_sub, fb_revs, fb_metas = _search_reviews_by_title(
            clean_title,
            fid or None,
            use_cache=use_cache,
            fetcher=fetcher,
        )
        if resolved_fid:
            fid = resolved_fid
        if fb_revs or fb_metas or (fb_sub and submission is None):
            if fb_sub is not None:
                submission = fb_sub
            reviews = fb_revs
            meta_reviews = fb_metas
            retrieval_mode = "search_reply_fallback"
            warning = None
        elif challenge_blocked:
            retrieval_mode = "challenge_blocked"
    elif challenge_blocked:
        retrieval_mode = "challenge_blocked"
        warning = (
            f"OpenReview /notes?forum={fid} returned HTTP 403 ChallengeRequiredError. "
            "Pass 'title' to retrieve peer reviews zero-auth via OpenReview v2 search, "
            "or set OPENREVIEW_TOKEN."
        )

    return {
        "forum_id": fid or None,
        "url": f"https://openreview.net/forum?id={fid}" if fid else None,
        "retrieval_mode": retrieval_mode,
        "submission": submission,
        "meta_reviews": meta_reviews,
        "reviews": reviews,
        "review_count": len(reviews),
        "meta_review_count": len(meta_reviews),
        "warning": warning,
    }
