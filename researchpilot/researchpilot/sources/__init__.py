"""Academic data source connectors for ResearchPilot."""
from __future__ import annotations

from researchpilot.sources.arxiv import fetch_arxiv_paper_text, search_arxiv
from researchpilot.sources.crossref import validate_doi
from researchpilot.sources.huggingface import (
    fetch_huggingface_dataset,
    fetch_huggingface_paper,
    search_huggingface_datasets,
    search_huggingface_papers,
)
from researchpilot.sources.openalex import expand_dois, search_openalex
from researchpilot.sources.openreview import fetch_openreview_reviews, search_openreview
from researchpilot.sources.semanticscholar import search_semanticscholar
from researchpilot.sources.unpaywall import lookup_open_access

__all__ = [
    "expand_dois",
    "fetch_arxiv_paper_text",
    "fetch_huggingface_dataset",
    "fetch_huggingface_paper",
    "fetch_openreview_reviews",
    "lookup_open_access",
    "search_arxiv",
    "search_huggingface_datasets",
    "search_huggingface_papers",
    "search_openalex",
    "search_openreview",
    "search_semanticscholar",
    "validate_doi",
]
