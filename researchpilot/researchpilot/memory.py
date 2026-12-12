"""Thesis memory manager compliant with schemas/thesis-memory.schema.json."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from researchpilot.common import (
    clean_arxiv_id,
    clean_doi,
    paper_aliases,
    paper_key,
    utc_now_iso,
)

VALID_DECISIONS = ("keep", "maybe", "reject")
_DECISION_TO_BUCKET = {
    "keep": "accepted_papers",
    "maybe": "maybe_papers",
    "reject": "rejected_papers",
}
_BUCKETS = ("accepted_papers", "maybe_papers", "rejected_papers")


@contextlib.contextmanager
def _memory_lock(path: Path) -> Iterator[None]:
    """Acquire an advisory exclusive file lock around read-modify-write memory operations."""
    if fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _count_unique_papers(memory: dict[str, Any]) -> int:
    seen: set[str] = set()
    unkeyed = 0
    for bucket in _BUCKETS:
        for paper in memory.get(bucket) or []:
            key = paper_key(paper)
            if key:
                seen.add(key)
            else:
                unkeyed += 1
    return len(seen) + unkeyed


def _ensure_memory_shape(memory: dict[str, Any]) -> dict[str, Any]:
    memory.setdefault("topic", "")
    for bucket in _BUCKETS:
        if not isinstance(memory.get(bucket), list):
            memory[bucket] = []
    for field in ("useful_keywords", "authors_to_watch", "open_questions"):
        if not isinstance(memory.get(field), list):
            memory[field] = []

    unique_count = _count_unique_papers(memory)
    stats = memory.get("screening_stats")
    if not isinstance(stats, dict):
        stats = {}
        memory["screening_stats"] = stats
    stats.setdefault("identified", unique_count)
    stats["deduplicated"] = unique_count
    stats.setdefault("updated_at", utc_now_iso())
    return memory


def init_memory(path: str | Path, topic: str, overwrite: bool = False) -> dict[str, Any]:
    """Initialize a new schema-compliant thesis-memory.json file."""
    cleaned_topic = (topic or "").strip()
    if not cleaned_topic:
        raise ValueError("topic must be a non-empty string")

    target = Path(path)
    with _memory_lock(target):
        if target.exists() and not overwrite:
            raise FileExistsError(f"Memory file already exists: {target}")

        memory: dict[str, Any] = {
            "topic": cleaned_topic,
            "accepted_papers": [],
            "maybe_papers": [],
            "rejected_papers": [],
            "useful_keywords": [],
            "authors_to_watch": [],
            "open_questions": [],
            "screening_stats": {
                "identified": 0,
                "deduplicated": 0,
                "updated_at": utc_now_iso(),
            },
        }
        save_memory(target, memory)
        return memory


def load_memory(path: str | Path) -> dict[str, Any]:
    """Load and normalize a thesis-memory.json file."""
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid thesis memory JSON in {target}: expected object")
    return _ensure_memory_shape(data)


def save_memory(path: str | Path, memory: dict[str, Any]) -> None:
    """Persist a thesis memory dict atomically to disk as formatted UTF-8 JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(memory, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".mem_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _normalize_paper(paper: dict[str, Any]) -> dict[str, Any]:
    entry = dict(paper)
    title = (entry.get("title") or "").strip()
    entry["title"] = title or "Untitled"

    if "doi" in entry:
        entry["doi"] = clean_doi(entry.get("doi"))

    raw_decision = str(entry.get("decision") or "maybe").strip().lower()
    entry["decision"] = raw_decision if raw_decision in VALID_DECISIONS else "maybe"
    return entry


def _merge_missing_metadata(existing: dict[str, Any], candidate: dict[str, Any]) -> None:
    for field in ("abstract", "doi", "arxiv_id", "open_access_url", "venue", "github_repo", "cited_by_count"):
        if not existing.get(field) and candidate.get(field):
            existing[field] = candidate[field]
    for list_field in ("claims", "methods", "limitations"):
        cand_vals = candidate.get(list_field) or []
        if cand_vals:
            existing.setdefault(list_field, [])
            _append_unique(existing[list_field], cand_vals)


def add_papers(path: str | Path, papers: list[dict[str, Any]]) -> dict[str, Any]:
    """Add papers into thesis memory with cross-bucket alias deduplication and metadata merge."""
    target = Path(path)
    with _memory_lock(target):
        memory = load_memory(target)

        alias_to_paper: dict[str, dict[str, Any]] = {}
        for bucket in _BUCKETS:
            for existing in memory[bucket]:
                for alias in paper_aliases(existing):
                    alias_to_paper[alias] = existing
                key = paper_key(existing)
                if key:
                    alias_to_paper.setdefault(key, existing)

        added = 0
        skipped_duplicates = 0
        for raw_paper in papers:
            entry = _normalize_paper(raw_paper)
            aliases = paper_aliases(entry)
            key = paper_key(entry)
            if key and key not in aliases:
                aliases.insert(0, key)

            matched_existing: dict[str, Any] | None = None
            for alias in aliases:
                if alias in alias_to_paper:
                    matched_existing = alias_to_paper[alias]
                    break

            if matched_existing is not None:
                _merge_missing_metadata(matched_existing, entry)
                for alias in aliases:
                    alias_to_paper.setdefault(alias, matched_existing)
                skipped_duplicates += 1
                continue

            target_bucket = _DECISION_TO_BUCKET[entry["decision"]]
            memory[target_bucket].append(entry)
            for alias in aliases:
                alias_to_paper[alias] = entry
            added += 1

        stats = memory["screening_stats"]
        stats["identified"] = int(stats.get("identified") or 0) + len(papers)
        stats["deduplicated"] = _count_unique_papers(memory)
        stats["updated_at"] = utc_now_iso()

        save_memory(target, memory)
        return {
            "added": added,
            "skipped_duplicates": skipped_duplicates,
            "summary": get_summary(memory),
        }


def _find_paper(memory: dict[str, Any], identifier: str) -> tuple[str, int, dict[str, Any]]:
    ident = (identifier or "").strip()
    if not ident:
        raise KeyError("Empty paper identifier")

    ident_doi = clean_doi(ident)
    ident_doi_lower = ident_doi.lower() if ident_doi else None
    ident_arxiv = clean_arxiv_id(ident, strip_version=True)
    ident_arxiv_lower = ident_arxiv.lower() if ident_arxiv else None
    ident_lower = ident.lower()

    # Priority 1: normalized DOI match
    if ident_doi_lower:
        for bucket in _BUCKETS:
            for idx, paper in enumerate(memory[bucket]):
                p_doi = clean_doi(paper.get("doi"))
                if p_doi and p_doi.lower() == ident_doi_lower:
                    return bucket, idx, paper

    # Priority 2: canonical base arXiv ID match
    if ident_arxiv_lower:
        for bucket in _BUCKETS:
            for idx, paper in enumerate(memory[bucket]):
                p_arxiv = clean_arxiv_id(paper.get("arxiv_id"), strip_version=True)
                if p_arxiv and p_arxiv.lower() == ident_arxiv_lower:
                    return bucket, idx, paper

    # Priority 3: exact paper_key match
    for bucket in _BUCKETS:
        for idx, paper in enumerate(memory[bucket]):
            if paper_key(paper) == ident_lower:
                return bucket, idx, paper

    # Priority 4: case-insensitive exact title match
    for bucket in _BUCKETS:
        for idx, paper in enumerate(memory[bucket]):
            title = (paper.get("title") or "").strip().lower()
            if title and title == ident_lower:
                return bucket, idx, paper

    # Priority 5: unambiguous case-insensitive title substring match
    substring_matches: list[tuple[str, int, dict[str, Any]]] = []
    for bucket in _BUCKETS:
        for idx, paper in enumerate(memory[bucket]):
            title = (paper.get("title") or "").strip().lower()
            if title and ident_lower in title:
                substring_matches.append((bucket, idx, paper))
    if len(substring_matches) == 1:
        return substring_matches[0]
    if len(substring_matches) > 1:
        titles = ", ".join(repr(p.get("title")) for _, _, p in substring_matches[:3])
        raise KeyError(
            f"Ambiguous paper identifier {identifier!r}; matched {len(substring_matches)} papers ({titles}). "
            "Use a DOI, arXiv ID, or full title."
        )

    raise KeyError(f"Paper not found for identifier: {identifier!r}")


def set_decision(
    path: str | Path,
    identifier: str,
    decision: str,
    notes: str | None = None,
) -> dict[str, Any]:
    """Update a paper's screening decision (and optional notes), moving buckets if needed."""
    normalized_decision = (decision or "").strip().lower()
    if normalized_decision not in VALID_DECISIONS:
        raise ValueError(f"decision must be one of {VALID_DECISIONS}, got {decision!r}")

    target = Path(path)
    with _memory_lock(target):
        memory = load_memory(target)
        src_bucket, idx, paper = _find_paper(memory, identifier)
        target_bucket = _DECISION_TO_BUCKET[normalized_decision]

        paper["decision"] = normalized_decision
        if notes is not None:
            note_text = notes.strip()
            if note_text:
                existing = (paper.get("notes") or "").strip()
                if existing and note_text not in existing:
                    paper["notes"] = f"{existing}; {note_text}"
                elif not existing:
                    paper["notes"] = note_text

        if src_bucket != target_bucket:
            memory[src_bucket].pop(idx)
            memory[target_bucket].append(paper)

        stats = memory["screening_stats"]
        stats["deduplicated"] = _count_unique_papers(memory)
        stats["updated_at"] = utc_now_iso()

        save_memory(target, memory)
        return paper


def annotate_paper(
    path: str | Path,
    identifier: str,
    claims: list[str] | None = None,
    methods: list[str] | None = None,
    limitations: list[str] | None = None,
    venue: str | None = None,
    abstract: str | None = None,
    notes: str | None = None,
    decision: str | None = None,
) -> dict[str, Any]:
    """Attach structured claims, methods, limitations, venue, and optional decision to a tracked paper."""
    target = Path(path)
    with _memory_lock(target):
        memory = load_memory(target)
        src_bucket, idx, paper = _find_paper(memory, identifier)

        for field, values in (
            ("claims", claims),
            ("methods", methods),
            ("limitations", limitations),
        ):
            if values:
                if not isinstance(paper.get(field), list):
                    paper[field] = []
                _append_unique(paper[field], values)

        if venue and venue.strip():
            paper["venue"] = venue.strip()
        if abstract and abstract.strip():
            paper["abstract"] = abstract.strip()
        if notes and notes.strip():
            existing = (paper.get("notes") or "").strip()
            if existing and notes.strip() not in existing:
                paper["notes"] = f"{existing}; {notes.strip()}"
            elif not existing:
                paper["notes"] = notes.strip()

        if decision is not None:
            normalized = decision.strip().lower()
            if normalized not in VALID_DECISIONS:
                raise ValueError(f"decision must be one of {VALID_DECISIONS}, got {decision!r}")
            paper["decision"] = normalized
            target_bucket = _DECISION_TO_BUCKET[normalized]
            if src_bucket != target_bucket:
                memory[src_bucket].pop(idx)
                memory[target_bucket].append(paper)

        memory["screening_stats"]["deduplicated"] = _count_unique_papers(memory)
        memory["screening_stats"]["updated_at"] = utc_now_iso()
        save_memory(target, memory)
        return paper


def _append_unique(target: list[str], items: list[str] | None) -> None:
    if not items:
        return
    seen = {existing.strip().lower() for existing in target if existing.strip()}
    for item in items:
        cleaned = (item or "").strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            target.append(cleaned)


def add_metadata(
    path: str | Path,
    keywords: list[str] | None = None,
    authors: list[str] | None = None,
    open_questions: list[str] | None = None,
) -> dict[str, Any]:
    """Append unique keywords, authors_to_watch, and open_questions preserving order."""
    target = Path(path)
    with _memory_lock(target):
        memory = load_memory(target)
        _append_unique(memory["useful_keywords"], keywords)
        _append_unique(memory["authors_to_watch"], authors)
        _append_unique(memory["open_questions"], open_questions)
        memory["screening_stats"]["updated_at"] = utc_now_iso()
        save_memory(target, memory)
        return memory


def get_summary(memory: dict[str, Any]) -> dict[str, Any]:
    """Return counts and screening summary for a thesis memory object."""
    accepted = memory.get("accepted_papers") or []
    maybe = memory.get("maybe_papers") or []
    rejected = memory.get("rejected_papers") or []
    total_unique = _count_unique_papers(memory)
    stats = memory.get("screening_stats") or {}
    identified = stats.get("identified")
    if identified is None:
        identified = total_unique

    return {
        "topic": memory.get("topic", ""),
        "accepted_count": len(accepted),
        "maybe_count": len(maybe),
        "rejected_count": len(rejected),
        "total_unique": total_unique,
        "identified": int(identified),
        "useful_keywords_count": len(memory.get("useful_keywords") or []),
        "authors_to_watch_count": len(memory.get("authors_to_watch") or []),
        "open_questions_count": len(memory.get("open_questions") or []),
    }
