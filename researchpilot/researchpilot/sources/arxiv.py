"""arXiv Atom API search and full-text HTML reader connector for ResearchPilot."""
from __future__ import annotations

import datetime
import re
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

from researchpilot.common import clean_arxiv_id, clean_doi, fetch_text, utc_now_iso

ARXIV_BASE = "https://export.arxiv.org/api/query"
ARXIV_HTML_BASE = "https://arxiv.org/html"

ATOM_NS = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
VALID_SORT_BY = {"relevance", "submittedDate", "lastUpdatedDate"}
_YEAR_RE = re.compile(r"^\s*(\d{4})")
_EXPLICIT_OP_RE = re.compile(r"\b(?:ti|abs|au|cat|all|co|jr|rn|id):|\b(?:AND|OR|ANDNOT)\b")
_TOKEN_RE = re.compile(r'"[^"]+"|\S+')
_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
    "in", "into", "is", "of", "on", "or", "that", "the", "to", "using", "via", "with",
}


def _collapse_ws(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.split())


def _extract_arxiv_id(entry_id: str) -> str | None:
    if not entry_id:
        return None
    if "/abs/" in entry_id:
        extracted = entry_id.split("/abs/", 1)[1].strip("/")
        return extracted or None
    tail = entry_id.rstrip("/").rsplit("/", 1)[-1].strip()
    return tail or None


def build_arxiv_query_expr(
    query: str,
    year_from: int | None = None,
    categories: list[str] | None = None,
) -> str:
    """Convert a natural-language query into a proper AND-joined arXiv Lucene query.

    Explicit arXiv queries containing field prefixes (``ti:``, ``cat:``, ``all:``)
    or boolean operators (``AND``, ``OR``, ``ANDNOT``) are preserved verbatim.
    """
    raw = (query or "").strip()
    if not raw:
        raise ValueError("arXiv query must be non-empty.")

    if _EXPLICIT_OP_RE.search(raw):
        base_expr = raw
    else:
        tokens = _TOKEN_RE.findall(raw)
        clauses: list[str] = []
        for tok in tokens:
            if tok.startswith('"') and tok.endswith('"') and len(tok) > 2:
                clauses.append(f"all:{tok}")
            else:
                cleaned = tok.strip(".,;:()[]{}")
                if not cleaned:
                    continue
                if cleaned.lower() in _STOP_WORDS and len(tokens) > 2:
                    continue
                clauses.append(f"all:{cleaned}")
        if not clauses:
            clauses = [f"all:{tok}" for tok in tokens]
        base_expr = " AND ".join(clauses)

    parts = [f"({base_expr})" if (year_from or categories) and " " in base_expr else base_expr]

    if categories:
        clean_cats = [c.strip() for c in categories if c and c.strip()]
        if clean_cats:
            cat_expr = " OR ".join(f"cat:{c}" for c in clean_cats)
            parts.append(f"({cat_expr})" if len(clean_cats) > 1 else cat_expr)

    if year_from is not None:
        end_year = max(datetime.date.today().year + 1, year_from)
        parts.append(f"submittedDate:[{int(year_from)}01010000 TO {end_year}12312359]")

    return " AND ".join(parts)


def build_arxiv_url(
    query: str,
    max_results: int = 10,
    sort_by: str = "relevance",
    year_from: int | None = None,
    categories: list[str] | None = None,
) -> str:
    """Build an arXiv Atom API query URL."""
    if sort_by not in VALID_SORT_BY:
        raise ValueError(
            f"Invalid sort_by {sort_by!r}; expected one of {sorted(VALID_SORT_BY)}."
        )
    clamped = max(1, min(int(max_results), 100))
    search_expr = build_arxiv_query_expr(query, year_from=year_from, categories=categories)
    params = {
        "search_query": search_expr,
        "start": "0",
        "max_results": str(clamped),
        "sortBy": sort_by,
        "sortOrder": "descending",
    }
    return f"{ARXIV_BASE}?{urllib.parse.urlencode(params)}"


def parse_arxiv_atom(
    xml_text: str,
    year_from: int | None = None,
) -> list[dict[str, Any]]:
    """Parse an arXiv Atom feed into normalized paper dicts matching paper.schema.json."""
    if not xml_text or not xml_text.strip():
        return []

    root = ET.fromstring(xml_text)
    papers: list[dict[str, Any]] = []

    for entry in root.findall(f"{ATOM_NS}entry"):
        entry_id = (entry.findtext(f"{ATOM_NS}id") or "").strip()
        if entry_id.startswith("http://arxiv.org/api/errors"):
            continue

        published_raw = entry.findtext(f"{ATOM_NS}published") or ""
        year_match = _YEAR_RE.match(published_raw)
        year = int(year_match.group(1)) if year_match else None
        if year_from is not None and year is not None and year < year_from:
            continue

        title = _collapse_ws(entry.findtext(f"{ATOM_NS}title")) or "Untitled"

        authors: list[str] = []
        for author_el in entry.findall(f"{ATOM_NS}author"):
            name = _collapse_ws(author_el.findtext(f"{ATOM_NS}name"))
            if name:
                authors.append(name)

        doi = clean_doi(entry.findtext(f"{ARXIV_NS}doi"))
        abstract = _collapse_ws(entry.findtext(f"{ATOM_NS}summary")) or None
        comment = _collapse_ws(entry.findtext(f"{ARXIV_NS}comment")) or None
        journal_ref = _collapse_ws(entry.findtext(f"{ARXIV_NS}journal_ref")) or None

        categories: list[str] = []
        for cat_el in entry.findall(f"{ATOM_NS}category"):
            term = (cat_el.attrib.get("term") or "").strip()
            if term and term not in categories:
                categories.append(term)

        html_link: str | None = None
        pdf_link: str | None = None
        for link_el in entry.findall(f"{ATOM_NS}link"):
            href = (link_el.attrib.get("href") or "").strip()
            if not href:
                continue
            rel = (link_el.attrib.get("rel") or "").strip()
            link_type = (link_el.attrib.get("type") or "").strip()
            link_title = (link_el.attrib.get("title") or "").strip()
            if (link_title == "pdf" or link_type == "application/pdf") and not pdf_link:
                pdf_link = href
            elif (rel == "alternate" or link_type == "text/html") and not html_link:
                html_link = href

        url = entry_id or html_link or None
        arxiv_id = _extract_arxiv_id(entry_id or html_link or "")
        arxiv_id_base = clean_arxiv_id(arxiv_id, strip_version=True)
        open_access_url = pdf_link or (
            f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else None
        )

        paper: dict[str, Any] = {
            "title": title,
            "authors": authors,
            "year": year,
            "doi": doi,
            "url": url,
            "abstract": abstract,
            "claims": [],
            "methods": [],
            "limitations": [],
            "open_access_url": open_access_url,
            "arxiv_id": arxiv_id,
            "arxiv_id_base": arxiv_id_base,
            "categories": categories,
            "source": "arXiv",
            "decision": "maybe",
            "notes": "",
        }
        if journal_ref:
            paper["venue"] = journal_ref
        elif comment:
            paper["comment"] = comment
        papers.append(paper)

    return papers


def search_arxiv(
    query: str,
    year_from: int | None = None,
    max_results: int = 10,
    sort_by: str = "relevance",
    categories: list[str] | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Search arXiv and return an evidence-card-compatible dictionary."""
    url = build_arxiv_url(
        query=query,
        max_results=max_results,
        sort_by=sort_by,
        year_from=year_from,
        categories=categories,
    )
    xml_text = fetch_text(url, use_cache=use_cache, cache_ext="xml")
    papers = parse_arxiv_atom(xml_text, year_from=year_from)
    return {
        "query": query,
        "platform": "arXiv",
        "api_url": url,
        "searched_at": utc_now_iso(),
        "total_results": len(papers),
        "summary": None,
        "papers": papers,
        "gaps": [],
    }


class _ArxivHTMLTextExtractor(HTMLParser):
    """Stdlib HTML-to-Markdown-ish extractor for arXiv LaTeXML HTML papers."""

    _SKIP_TAGS = {"script", "style", "nav", "header", "footer", "svg", "math", "noscript"}
    _HEADING_TAGS = {"h1", "h2", "h3", "h4"}
    _BLOCK_TAGS = {"p", "li", "div", "section", "tr", "blockquote", "figcaption"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_article = False
        self._found_article = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "article":
            self._in_article = True
            self._found_article = True
            return
        if tag_l in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag_l in self._HEADING_TAGS:
            level = int(tag_l[1])
            self._parts.append(f"\n\n{'#' * level} ")
        elif tag_l in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "article":
            self._in_article = False
            return
        if tag_l in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and tag_l in self._HEADING_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._found_article and not self._in_article:
            return
        if data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        cleaned = "\n".join(line for line in lines if line)
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def fetch_arxiv_paper_text(
    raw_arxiv_id: str,
    max_chars: int = 30000,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch readable full text from arXiv HTML (falling back to Atom metadata + abstract)."""
    base_id = clean_arxiv_id(raw_arxiv_id, strip_version=True)
    if not base_id:
        raise ValueError(f"Invalid arXiv identifier: {raw_arxiv_id!r}")

    # First get canonical metadata via id_list
    meta_url = f"{ARXIV_BASE}?{urllib.parse.urlencode({'id_list': base_id})}"
    meta_paper: dict[str, Any] = {}
    try:
        xml_text = fetch_text(meta_url, use_cache=use_cache, cache_ext="xml")
        parsed = parse_arxiv_atom(xml_text)
        if parsed:
            meta_paper = parsed[0]
    except Exception:
        pass

    html_url = f"{ARXIV_HTML_BASE}/{base_id}"
    full_text = ""
    source_mode = "abstract_only"
    try:
        html_body = fetch_text(html_url, timeout=20, retries=1, use_cache=use_cache, cache_ext="html")
        parser = _ArxivHTMLTextExtractor()
        parser.feed(html_body)
        extracted = parser.get_text()
        # Strip arXiv HTML chrome/banners that precede the paper's H1 title
        h1_idx = extracted.find("\n# ")
        if 0 <= h1_idx < 1500:
            extracted = extracted[h1_idx + 1 :]
        # Trim trailing References/Bibliography section to maximize useful content budget
        extracted = re.split(r"\n#+\s+(?:References|Bibliography)\b", extracted, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if len(extracted) > 200:
            full_text = extracted[:max_chars]
            source_mode = "arxiv_html"
    except Exception:
        pass

    if not full_text:
        full_text = meta_paper.get("abstract") or ""

    return {
        "arxiv_id": meta_paper.get("arxiv_id") or base_id,
        "arxiv_id_base": base_id,
        "title": meta_paper.get("title") or base_id,
        "authors": meta_paper.get("authors") or [],
        "year": meta_paper.get("year"),
        "categories": meta_paper.get("categories") or [],
        "abstract": meta_paper.get("abstract"),
        "pdf_url": meta_paper.get("open_access_url") or f"https://arxiv.org/pdf/{base_id}.pdf",
        "html_url": html_url,
        "source_mode": source_mode,
        "truncated": source_mode == "arxiv_html" and len(full_text) >= max_chars,
        "text": full_text,
    }
