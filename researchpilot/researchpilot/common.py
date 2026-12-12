"""Shared stdlib-only HTTP, caching, DOI, and timestamp helpers for ResearchPilot."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "ResearchPilot/2.0 (https://github.com/JosephElvisMaman1/ResearchPilot-Skills)"
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", re.IGNORECASE)
_ARXIV_PREFIX_RE = re.compile(
    r"^(?:https?://arxiv\.org/(?:abs|pdf|html)/|arXiv:)", re.IGNORECASE
)
_ARXIV_DOI_RE = re.compile(r"^10\.48550/arXiv\.(.+)$", re.IGNORECASE)
_ARXIV_VERSION_RE = re.compile(r"v\d+$", re.IGNORECASE)
_TITLE_NORM_RE = re.compile(r"[^a-z0-9]+")


def clean_doi(raw: str | None) -> str | None:
    """Normalize a DOI string while preserving balanced internal parentheses."""
    if not raw:
        return None
    cleaned = _DOI_PREFIX_RE.sub("", raw.strip()).strip()
    while cleaned:
        last = cleaned[-1]
        if last in ".,;":
            cleaned = cleaned[:-1]
        elif last == ")" and cleaned.count(")") > cleaned.count("("):
            cleaned = cleaned[:-1]
        elif last == "]" and cleaned.count("]") > cleaned.count("["):
            cleaned = cleaned[:-1]
        elif last == "}" and cleaned.count("}") > cleaned.count("{"):
            cleaned = cleaned[:-1]
        else:
            break
    return cleaned or None


def clean_arxiv_id(raw: str | None, strip_version: bool = False) -> str | None:
    """Normalize an arXiv identifier (URL, arXiv: prefix, or arXiv DOI)."""
    if not raw:
        return None
    val = raw.strip()
    doi_match = _ARXIV_DOI_RE.match(clean_doi(val) or "")
    if doi_match:
        val = doi_match.group(1)
    else:
        val = _ARXIV_PREFIX_RE.sub("", val)
    val = val.strip().rstrip("/")
    if val.lower().endswith(".pdf"):
        val = val[:-4]
    if strip_version:
        val = _ARXIV_VERSION_RE.sub("", val)
    return val or None


def extract_arxiv_id_from_doi(doi: str | None) -> str | None:
    """Return canonical base arXiv ID if DOI is a DataCite arXiv DOI (10.48550/arXiv.*)."""
    cleaned = clean_doi(doi)
    if not cleaned:
        return None
    match = _ARXIV_DOI_RE.match(cleaned)
    if not match:
        return None
    return _ARXIV_VERSION_RE.sub("", match.group(1).strip()) or None


def normalize_title(title: str | None) -> str:
    """Return lowercase alphanumeric-only normalized title for cross-source matching."""
    if not title:
        return ""
    return _TITLE_NORM_RE.sub(" ", title.lower()).strip()


def paper_aliases(paper: dict[str, Any]) -> list[str]:
    """Return all canonical deduplication aliases for a paper (DOI, base arXiv ID, title+year)."""
    aliases: list[str] = []
    doi = clean_doi(paper.get("doi"))
    if doi:
        aliases.append(f"doi:{doi.lower()}")
        arxiv_from_doi = extract_arxiv_id_from_doi(doi)
        if arxiv_from_doi:
            aliases.append(f"arxiv:{arxiv_from_doi.lower()}")

    arxiv_base = clean_arxiv_id(paper.get("arxiv_id"), strip_version=True)
    if arxiv_base:
        key = f"arxiv:{arxiv_base.lower()}"
        if key not in aliases:
            aliases.append(key)
        synth_doi = f"doi:10.48550/arxiv.{arxiv_base.lower()}"
        if synth_doi not in aliases:
            aliases.append(synth_doi)

    or_id = (paper.get("openreview_id") or "").strip()
    if or_id:
        aliases.append(f"openreview:{or_id}")

    norm_title = normalize_title(paper.get("title"))
    if norm_title and norm_title != "untitled" and len(norm_title) >= 12:
        year = paper.get("year")
        if year:
            aliases.append(f"titleyear:{norm_title}:{year}")
        else:
            aliases.append(f"title:{norm_title}")

    return aliases


def paper_key(paper: dict[str, Any]) -> str:
    """Return a canonical deduplication key for a paper dict (DOI, arXiv ID, URL, or title)."""
    doi = clean_doi(paper.get("doi"))
    if doi:
        return f"doi:{doi.lower()}"
    arxiv_base = clean_arxiv_id(paper.get("arxiv_id"), strip_version=True)
    if arxiv_base:
        return f"arxiv:{arxiv_base.lower()}"
    url = (paper.get("url") or "").strip().lower()
    if url:
        return f"url:{url}"
    title = re.sub(r"\s+", " ", (paper.get("title") or "").strip().lower())
    return f"title:{title}" if title else ""


def default_email(cli_email: str | None = None) -> str | None:
    """Return CLI email or fall back to RESEARCHPILOT_EMAIL environment variable."""
    if cli_email and cli_email.strip():
        return cli_email.strip()
    env_email = os.environ.get("RESEARCHPILOT_EMAIL", "").strip()
    return env_email or None


def openalex_api_key() -> str | None:
    """Return optional OPENALEX_API_KEY from the environment."""
    val = os.environ.get("OPENALEX_API_KEY", "").strip()
    return val or None


def s2_api_key() -> str | None:
    """Return optional Semantic Scholar API key from S2_API_KEY or SEMANTIC_SCHOLAR_API_KEY."""
    val = (
        os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        or os.environ.get("S2_API_KEY")
        or ""
    ).strip()
    return val or None


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cache_disabled() -> bool:
    return os.environ.get("RESEARCHPILOT_NO_CACHE", "").strip().lower() in {"1", "true", "yes"}


def _cache_key(url: str, headers: dict[str, str] | None = None) -> str:
    if not headers:
        return url
    filtered = sorted(
        (k.lower(), v)
        for k, v in headers.items()
        if k.lower() not in {"user-agent"}
    )
    if not filtered:
        return url
    return url + "\n" + json.dumps(filtered, separators=(",", ":"))


def _cache_path(url: str, ext: str = "json", headers: dict[str, str] | None = None) -> Path:
    cache_dir = Path(os.environ.get("RESEARCHPILOT_CACHE_DIR") or (Path.home() / ".cache" / "researchpilot"))
    digest = hashlib.sha256(_cache_key(url, headers).encode("utf-8")).hexdigest()
    return cache_dir / f"{digest}.{ext}"


def _read_cache_text(
    url: str,
    ttl: int,
    ext: str = "json",
    headers: dict[str, str] | None = None,
) -> str | None:
    if ttl <= 0 or _cache_disabled():
        return None
    path = _cache_path(url, ext=ext, headers=headers)
    try:
        if not path.exists():
            return None
        if (time.time() - path.stat().st_mtime) > ttl:
            return None
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _write_cache_text(
    url: str,
    text: str,
    ext: str = "json",
    headers: dict[str, str] | None = None,
) -> None:
    if _cache_disabled():
        return
    path = _cache_path(url, ext=ext, headers=headers)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=f".{ext}", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass


def fetch_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
    retries: int = 2,
    backoff: float = 1.0,
    use_cache: bool = True,
    cache_ttl: int = 86400,
    cache_ext: str = "txt",
) -> str:
    """Fetch UTF-8 text from a URL with optional atomic disk cache and retry/backoff."""
    if use_cache:
        cached = _read_cache_text(url, cache_ttl, ext=cache_ext, headers=headers)
        if cached is not None:
            return cached

    req_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    last_exc: Exception | None = None

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                if use_cache and cache_ttl > 0:
                    _write_cache_text(url, text, ext=cache_ext, headers=headers)
                return text
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = backoff * (2**attempt)
                if retry_after and retry_after.isdigit():
                    delay = max(delay, min(float(retry_after), 10.0))
                time.sleep(delay)
                continue
            raise
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
        ) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(backoff * (2**attempt))
                continue
            raise

    assert last_exc is not None
    raise last_exc


def fetch_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
    retries: int = 2,
    backoff: float = 1.0,
    use_cache: bool = True,
    cache_ttl: int = 86400,
) -> Any:
    """Fetch JSON from a URL with corrupt-cache recovery, atomic disk cache, and retry/backoff."""
    if use_cache:
        cached = _read_cache_text(url, cache_ttl, ext="json", headers=headers)
        if cached is not None:
            try:
                return json.loads(cached)
            except json.JSONDecodeError:
                try:
                    _cache_path(url, ext="json", headers=headers).unlink(missing_ok=True)
                except OSError:
                    pass

    raw = fetch_text(
        url,
        headers=headers,
        timeout=timeout,
        retries=retries,
        backoff=backoff,
        use_cache=False,
        cache_ttl=cache_ttl,
        cache_ext="json",
    )
    parsed = json.loads(raw)
    if use_cache and cache_ttl > 0:
        _write_cache_text(url, raw, ext="json", headers=headers)
    return parsed
