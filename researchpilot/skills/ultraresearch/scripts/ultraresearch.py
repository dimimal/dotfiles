#!/usr/bin/env python3
"""ultraresearch — deterministic multi-agent academic research fleet for Copilot CLI.

Orchestrates ResearchPilot APIs + parallel headless `copilot -p` (`gemini-4-neon`) children:
  1. Plan      : 1 cheap call decomposes topic -> queries, arXiv categories, HF dataset queries, lenses
  2. Retrieve  : Python parallel HTTP across OpenAlex, arXiv, HuggingFace Papers/Datasets, OpenReview
                 + cross-source alias dedup + OpenAlex citation snowballing + DOI/retraction checks
  3. Screen    : 1 call classifies keep/maybe/reject + picks deep-read set; Python fetches arXiv HTML
                 full text and OpenReview peer reviews and updates thesis-memory.json
  4. Lenses    : parallel specialist lenses (taxonomy, datasets, empirics, critique, gaps) emit atomic
                 claims bound to corpus IDs (P#/D#) and verbatim excerpts
  5. Verify    : Python mechanical ID/retraction/quote check + parallel adversarial verifier calls
                 (`effort=high`); keep iff model-keep AND score >= threshold; persists annotations
  6. Synth     : grounded report strictly from verified claims + mechanical `audit_draft` gate
                 + exports report.md, references.bib, evidence-matrix.md, thesis-memory.json, run.json

Stdlib + ResearchPilot only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import copilot_fleet as fleet  # noqa: E402

__version__ = "1.0.0"

DEFAULT_MODEL = "gemini-4-neon"
STAGES = ("plan", "screen", "lens", "verify", "synth")
DEFAULT_EFFORTS = {
    "plan": "low",
    "screen": "medium",
    "lens": "medium",
    "verify": "high",
    "synth": "high",
}
DENY_TOOLS = ("apply_patch", "bash", "shell", "task")
PROMPT_BYTES_MAX = 110_000  # Safely under Linux 128 KiB MAX_ARG_STRLEN
CS_DEFAULT_CATEGORIES = ["cs.AI", "cs.CL", "cs.LG"]

LENS_SPECS: dict[str, dict[str, Any]] = {
    "taxonomy": {
        "title": "Methodology & Architecture Taxonomy",
        "domains": {"cs", "general"},
        "prompt": (
            "Lens: METHODOLOGY & ARCHITECTURE TAXONOMY. Map the major paradigms, system architectures, "
            "data-generation pipelines, verification/execution loops, and design trade-offs across the "
            "corpus. Group papers cleanly by mechanism (e.g., sandbox execution vs. AST/schema checks, "
            "multi-agent simulation vs. seed-to-tree synthesis, SFT vs. preference/RL trajectories) and "
            "contrast concrete trade-offs."
        ),
    },
    "datasets": {
        "title": "Datasets, Benchmarks & Artifacts",
        "domains": {"cs"},
        "prompt": (
            "Lens: DATASETS, BENCHMARKS & ARTIFACTS. Catalog the concrete datasets, benchmarks, and "
            "HuggingFace artifacts in the corpus: scale (examples/APIs/domains/turns), schema & tool "
            "representation, synthetic vs. real execution grounding, licensing, contamination/dedup "
            "filtering, and which benchmarks test which capabilities (single-turn, multi-turn, parallel, "
            "abstention/irrelevant tools, recovery from tool errors)."
        ),
    },
    "empirics": {
        "title": "Empirical Findings & Quantitative Comparisons",
        "domains": {"cs", "general"},
        "prompt": (
            "Lens: EMPIRICAL FINDINGS & QUANTITATIVE EVIDENCE. Extract concrete experimental outcomes, "
            "ablation gains, scaling behavior (data size vs. diversity vs. verification strictness), "
            "model-size transfer results, and benchmark comparisons. Quote exact numbers, datasets, and "
            "baselines ONLY when explicitly stated in the provided text."
        ),
    },
    "critique": {
        "title": "Limitations, Failure Modes & Validity Threats",
        "domains": {"cs", "general"},
        "prompt": (
            "Lens: CRITICAL EVALUATION, LIMITATIONS & PEER-REVIEW WEAKNESSES. Identify methodological "
            "flaws, synthetic distribution shift, mock-vs-real API gaps, benchmark saturation/leakage, "
            "LLM-as-a-judge bias, OpenReview reviewer critiques, compute/cost bottlenecks, and failure "
            "modes (hallucinated parameters, cascading multi-turn errors, brittle error recovery)."
        ),
    },
    "gaps": {
        "title": "Open Problems, Contradictions & Research Frontier",
        "domains": {"cs", "general"},
        "prompt": (
            "Lens: OPEN PROBLEMS, CONTRADICTIONS & NEXT EXPERIMENTS. Surface unresolved tensions or "
            "contradictions across papers, under-explored regimes (e.g., stateful environments, long-horizon "
            "tool composition, multimodal/MCP tools, preference/RLVR data, safety/permission boundaries), "
            "and concrete high-leverage experimental directions grounded in gaps identified by the corpus."
        ),
    },
}


# ============================ Environment & discovery ==========================================


def bootstrap_researchpilot(explicit_repo: str | None = None) -> Path | None:
    """Locate and add the ResearchPilot-Skills repo to sys.path so `import researchpilot` works."""
    candidates: list[Path] = []
    if explicit_repo:
        candidates.append(Path(explicit_repo).expanduser())
    env_repo = os.environ.get("RESEARCHPILOT_REPO")
    if env_repo:
        candidates.append(Path(env_repo).expanduser())

    # Check ~/.copilot/mcp-config.json for registered PYTHONPATH
    mcp_cfg = Path.home() / ".copilot" / "mcp-config.json"
    if mcp_cfg.exists():
        try:
            loaded = json.loads(mcp_cfg.read_text(encoding="utf-8"))
            rp_env = (loaded.get("mcpServers") or {}).get("researchpilot", {}).get("env") or {}
            py_path = rp_env.get("PYTHONPATH")
            if isinstance(py_path, str) and py_path.strip():
                for part in py_path.split(os.pathsep):
                    if part.strip():
                        candidates.append(Path(part).expanduser())
        except Exception:
            pass

    # Check cwd and parent directories
    candidates.append(Path.cwd())
    candidates.append(SCRIPT_DIR.parents[2])

    for cand in candidates:
        if (cand / "researchpilot" / "__init__.py").exists():
            resolved = str(cand.resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            return cand.resolve()

    try:
        import researchpilot  # type: ignore[import-not-found]
        return Path(researchpilot.__file__).resolve().parents[1]
    except ImportError:
        return None


def discover_user_mcp_servers() -> list[str]:
    """Read configured MCP server names in ~/.copilot/mcp-config.json to disable them in child runs."""
    mcp_cfg = Path.home() / ".copilot" / "mcp-config.json"
    if not mcp_cfg.exists():
        return []
    try:
        loaded = json.loads(mcp_cfg.read_text(encoding="utf-8"))
        servers = loaded.get("mcpServers") or {}
        if isinstance(servers, dict):
            return sorted(str(k) for k in servers.keys())
    except Exception:
        pass
    return []


def resolve_stage_config(
    default_model: str = DEFAULT_MODEL,
    environ: dict[str, str] | None = None,
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Resolve per-stage models and reasoning efforts from env vars with strict validation."""
    env = os.environ if environ is None else environ
    models: dict[str, str | None] = {}
    efforts: dict[str, str | None] = {}
    for stage in STAGES:
        env_model = (env.get(f"ULTRARESEARCH_MODEL_{stage.upper()}") or "").strip()
        models[stage] = env_model or default_model
        raw_effort = env.get(f"ULTRARESEARCH_EFFORT_{stage.upper()}")
        if raw_effort is None:
            efforts[stage] = DEFAULT_EFFORTS[stage]
            continue
        val = raw_effort.strip().lower()
        if val in ("", "inherit", "session"):
            efforts[stage] = None
        elif val in fleet.EFFORT_LEVELS:
            efforts[stage] = val
        else:
            raise ValueError(
                f"ULTRARESEARCH_EFFORT_{stage.upper()}={raw_effort!r} is not one of "
                f"{fleet.EFFORT_LEVELS} (or 'inherit')"
            )
    return models, efforts


# ============================ JSON extraction & helpers ========================================


def extract_json(text: str) -> Any:
    """Tolerantly extract the first JSON object or array from model output."""
    if not text or not text.strip():
        return None
    raw = text.strip()
    # Strip markdown code fences if present
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    candidates = fenced + [raw]
    decoder = json.JSONDecoder()
    for cand in candidates:
        cand = cand.strip()
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            pass
        for idx, ch in enumerate(cand):
            if ch in "{[":
                try:
                    obj, _ = decoder.raw_decode(cand, idx)
                    return obj
                except json.JSONDecodeError:
                    continue
    return None


def _is_json_dict(text: str) -> bool:
    return isinstance(extract_json(text), dict)


def _is_json_list_or_dict(text: str) -> bool:
    val = extract_json(text)
    return isinstance(val, (dict, list))


def _trim_to_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or "research"


def _log(msg: str, verbose: bool) -> None:
    if verbose:
        print(msg, file=sys.stderr, flush=True)


# ============================ Corpus indexing & mechanical grounding ===========================


def assign_corpus_ids(
    papers: list[dict[str, Any]],
    datasets: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Assign stable P1..PN and D1..DK identifiers for unambiguous citation grounding."""
    paper_map: dict[str, dict[str, Any]] = {}
    for idx, paper in enumerate(papers, start=1):
        pid = f"P{idx}"
        entry = dict(paper)
        entry["_cid"] = pid
        paper_map[pid] = entry

    dataset_map: dict[str, dict[str, Any]] = {}
    for idx, ds in enumerate(datasets, start=1):
        did = f"D{idx}"
        entry = dict(ds)
        entry["_cid"] = did
        dataset_map[did] = entry

    return paper_map, dataset_map


def _paper_searchable_text(paper: dict[str, Any]) -> str:
    parts = [
        str(paper.get("title") or ""),
        str(paper.get("abstract") or ""),
        str(paper.get("_full_text") or ""),
        str(paper.get("venue") or ""),
        " ".join(str(x) for x in (paper.get("linked_datasets") or [])),
        " ".join(str(x) for x in (paper.get("linked_models") or [])),
    ]
    for rev in paper.get("_openreview_reviews") or []:
        if isinstance(rev, dict):
            parts.append(str(rev.get("rating") or ""))
            parts.append(str(rev.get("summary") or ""))
            parts.append(str(rev.get("strengths") or ""))
            parts.append(str(rev.get("weaknesses") or ""))
            parts.append(str(rev.get("review") or ""))
    for meta in paper.get("_openreview_meta_reviews") or []:
        if isinstance(meta, dict):
            parts.append(str(meta.get("decision") or ""))
            parts.append(str(meta.get("metareview") or ""))
    return " ".join(parts).lower()


def _dataset_searchable_text(ds: dict[str, Any]) -> str:
    parts = [
        str(ds.get("id") or ""),
        str(ds.get("author") or ""),
        str(ds.get("description") or ""),
        " ".join(ds.get("size_categories") or []),
        " ".join(ds.get("task_categories") or []),
        " ".join(ds.get("languages") or []),
        " ".join(ds.get("tags") or []),
        " ".join(ds.get("licenses") or []),
        " ".join(ds.get("linked_arxiv_ids") or []),
        str(ds.get("downloads") or ""),
        str(ds.get("likes") or ""),
    ]
    return " ".join(parts).lower()


def check_claim_mechanical_grounding(
    claim: dict[str, Any],
    paper_map: dict[str, dict[str, Any]],
    dataset_map: dict[str, dict[str, Any]],
    allowed_paper_ids: set[str],
) -> dict[str, Any]:
    """Mechanically verify cited corpus IDs, non-retraction, quote lexical grounding, and numbers."""
    raw_ids = claim.get("paper_ids") or claim.get("source_ids") or []
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    valid_pids: list[str] = []
    valid_dids: list[str] = []
    dropped_ids: list[str] = []

    for cid in raw_ids:
        token = str(cid).strip().upper()
        if token in allowed_paper_ids and token in paper_map:
            if not paper_map[token].get("retracted", False):
                if token not in valid_pids:
                    valid_pids.append(token)
            else:
                dropped_ids.append(f"{token}(retracted)")
        elif token in dataset_map:
            if token not in valid_dids:
                valid_dids.append(token)
        else:
            dropped_ids.append(token)

    if not valid_pids and not valid_dids:
        return {
            "passed": False,
            "reason": "no_valid_non_retracted_sources",
            "valid_paper_ids": [],
            "valid_dataset_ids": [],
            "dropped_ids": dropped_ids,
            "quote_overlap": 0.0,
            "numbers_grounded": False,
        }

    # Combine searchable text from all cited items
    corpus_text = " ".join(
        [_paper_searchable_text(paper_map[pid]) for pid in valid_pids]
        + [_dataset_searchable_text(dataset_map[did]) for did in valid_dids]
    )

    quote = str(claim.get("quote") or "").strip()
    quote_tokens = re.findall(r"[a-z0-9]{3,}", quote.lower())
    if quote_tokens:
        hits = sum(1 for tok in quote_tokens if tok in corpus_text)
        quote_overlap = round(hits / len(quote_tokens), 3)
    else:
        quote_overlap = 0.0

    # Check if quantitative numbers cited in quantitative_detail appear in corpus_text
    quant = str(claim.get("quantitative_detail") or "")
    nums = re.findall(r"\b\d+(?:[.,]\d+)?%?\b", quant)
    if nums:
        num_hits = 0
        norm_corpus = corpus_text.replace(",", "")
        for n in nums:
            clean_n = n.rstrip("%").replace(",", "")
            if clean_n in norm_corpus or n.lower() in corpus_text:
                num_hits += 1
        numbers_grounded = num_hits > 0
    else:
        numbers_grounded = True

    return {
        "passed": True,
        "reason": "ok",
        "valid_paper_ids": valid_pids,
        "valid_dataset_ids": valid_dids,
        "dropped_ids": dropped_ids,
        "quote_overlap": quote_overlap,
        "numbers_grounded": numbers_grounded,
    }


def _dedupe_claims(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Light lexical dedup across lenses so identical claims are merged before verification."""
    kept: list[dict[str, Any]] = []
    seen_sigs: list[tuple[set[str], set[str], int]] = []
    for cl in claims:
        text = str(cl.get("claim") or "").strip()
        if not text:
            continue
        words = set(re.findall(r"[a-z0-9]{4,}", text.lower()))
        pids = set(str(x).upper() for x in (cl.get("paper_ids") or []))
        merged = False
        for prev_words, prev_pids, idx in seen_sigs:
            if words and prev_words:
                jaccard = len(words & prev_words) / max(1, len(words | prev_words))
                if jaccard >= 0.65 and (not pids or not prev_pids or bool(pids & prev_pids)):
                    existing = kept[idx]
                    lenses = existing.setdefault("lenses", [existing.get("lens")])
                    if cl.get("lens") and cl.get("lens") not in lenses:
                        lenses.append(cl["lens"])
                    for pid in pids:
                        if pid not in existing["paper_ids"]:
                            existing["paper_ids"].append(pid)
                    merged = True
                    break
        if not merged:
            item = dict(cl)
            item["lenses"] = [cl.get("lens")] if cl.get("lens") else []
            item["paper_ids"] = sorted(pids)
            seen_sigs.append((words, pids, len(kept)))
            kept.append(item)
    return kept


# ============================ Prompt builders ==================================================


def _format_candidate_brief(pid: str, p: dict[str, Any]) -> str:
    authors = ", ".join((p.get("authors") or [])[:3])
    if len(p.get("authors") or []) > 3:
        authors += " et al."
    sources = "+".join(p.get("sources") or [str(p.get("source") or "?")])
    cites = p.get("cited_by_count")
    upvotes = p.get("upvotes")
    meta_bits = [f"year={p.get('year')}", f"sources={sources}"]
    if p.get("venue"):
        meta_bits.append(f"venue={p['venue']}")
    if cites is not None:
        meta_bits.append(f"cites={cites}")
    if upvotes is not None:
        meta_bits.append(f"hf_upvotes={upvotes}")
    if p.get("arxiv_id"):
        meta_bits.append(f"arXiv:{p['arxiv_id']}")
    if p.get("doi"):
        meta_bits.append(f"DOI:{p['doi']}")
    if p.get("openreview_id"):
        meta_bits.append(f"OR:{p['openreview_id']}")
    abstract = " ".join(str(p.get("abstract") or "").split())[:520]
    return f"[{pid}] {p.get('title')} ({authors}; {', '.join(meta_bits)})\nAbstract: {abstract}"


def _format_dataset_brief(did: str, ds: dict[str, Any]) -> str:
    licenses = ", ".join(ds.get("licenses") or []) or "unspecified"
    arxiv_ids = ", ".join(ds.get("linked_arxiv_ids") or []) or "none"
    sizes = ", ".join(ds.get("size_categories") or []) or "unspecified"
    tasks = ", ".join((ds.get("task_categories") or [])[:4])
    tags = ", ".join((ds.get("tags") or [])[:8])
    desc = " ".join(str(ds.get("description") or "").split())[:240]
    line = (
        f"[{did}] {ds.get('id')} | downloads={ds.get('downloads')} | likes={ds.get('likes')} "
        f"| size={sizes} | license={licenses} | linked_arxiv={arxiv_ids}"
    )
    if tasks:
        line += f" | tasks=[{tasks}]"
    line += f" | tags=[{tags}] | url={ds.get('url')}"
    if desc:
        line += f"\n    Description: {desc}"
    return line


def build_corpus_packet(
    kept_ids: list[str],
    paper_map: dict[str, dict[str, Any]],
    dataset_map: dict[str, dict[str, Any]],
    max_packet_chars: int = 86_000,
) -> str:
    """Build a bounded, full-text-enriched evidence packet safely below MAX_ARG_STRLEN."""
    sections: list[str] = []

    if dataset_map:
        ds_lines = ["=== HUGGINGFACE DATASETS ==="]
        for did, ds in dataset_map.items():
            ds_lines.append(_format_dataset_brief(did, ds))
        sections.append("\n".join(ds_lines))

    paper_blocks: list[str] = ["=== VERIFIED PAPERS ==="]
    fulltext_papers = [pid for pid in kept_ids if paper_map[pid].get("_full_text")]
    per_ft_budget = max(
        2500,
        min(
            10_000,
            (max_packet_chars - 12_000) // max(1, len(fulltext_papers)),
        ),
    )

    for pid in kept_ids:
        p = paper_map[pid]
        header = _format_candidate_brief(pid, p)
        extras: list[str] = []
        ft = p.get("_full_text")
        if ft:
            extras.append(f"Full-text excerpt ({p.get('_full_text_mode', 'html')}):\n{ft[:per_ft_budget]}")
        reviews = p.get("_openreview_reviews") or []
        meta_reviews = p.get("_openreview_meta_reviews") or []
        if reviews or meta_reviews:
            rev_bits = []
            for mr in meta_reviews[:1]:
                dec = mr.get("decision") or ""
                mr_text = " ".join(str(mr.get("metareview") or "").split())[:300]
                if dec or mr_text:
                    rev_bits.append(f"- [meta_review decision={dec}] {mr_text}")
            for r in reviews[:3]:
                strengths = " ".join(str(r.get("strengths") or "").split())[:200]
                weaknesses = " ".join(str(r.get("weaknesses") or r.get("review") or r.get("summary") or "").split())[:300]
                snippet = f"Strengths: {strengths} | Weaknesses: {weaknesses}" if strengths else weaknesses
                if snippet:
                    rev_bits.append(f"- [{r.get('type', 'review')} rating={r.get('rating')}] {snippet}")
            if rev_bits:
                extras.append("OpenReview peer reviews:\n" + "\n".join(rev_bits))
        if p.get("linked_datasets"):
            extras.append("HuggingFace linked datasets: " + ", ".join(p["linked_datasets"][:6]))
        block = header + ("\n" + "\n".join(extras) if extras else "")
        paper_blocks.append(block)

    sections.append("\n\n".join(paper_blocks))
    packet = "\n\n".join(sections)
    if len(packet) > max_packet_chars:
        packet = packet[:max_packet_chars] + "\n...[truncated to fit prompt budget]..."
    return packet


# ============================ Core pipeline stages =============================================


def stage_plan(
    topic: str,
    domain: str,
    user_categories: list[str] | None,
    include_datasets: bool,
    *,
    model: str | None,
    effort: str | None,
    work_dir: str,
    timeout: int,
    disable_mcps: list[str],
    verbose: bool,
) -> dict[str, Any]:
    """Stage 1: Expand research topic into multi-angle queries, categories, and screening rubric."""
    prompt = f"""You are a senior CS/ML research librarian planning a systematic literature review.

Research topic: {topic}
Domain mode: {domain}

Output ONLY a strict JSON object (no markdown fences, no prose) with keys:
- "queries": array of 3 to 4 distinct academic search queries (3-6 crisp technical keywords each, NO boolean operators) covering: (1) core papers/methods, (2) synthetic/automated generation pipelines or mechanisms, (3) benchmarks/datasets/evaluation, (4) failure modes/RL/preference or advanced variants.
- "arxiv_categories": array of 2 to 4 relevant arXiv categories (e.g. ["cs.CL", "cs.AI", "cs.LG"]) or [] if non-CS.
- "dataset_queries": array of 2 concise queries for HuggingFace Datasets (or [] if non-CS).
- "inclusion_criteria": array of 3 concrete inclusion rules for screening.
- "exclusion_criteria": array of 2 concrete exclusion rules for screening.
- "subquestions": array of 4 sharp research sub-questions this survey must answer.
"""
    _log(f"[stage 1/6: plan] model={model} effort={effort}", verbose)
    text, status = fleet.run_copilot(
        prompt,
        deny_tools=DENY_TOOLS,
        add_dir=work_dir,
        timeout=timeout,
        model=model,
        effort=effort,
        validate=_is_json_dict,
        retries=1,
        label="plan",
        verbose=verbose,
        disable_builtin_mcps=True,
        disable_mcp_servers=disable_mcps,
    )
    parsed = extract_json(text) if status == fleet.OK else None
    if not isinstance(parsed, dict) or not parsed.get("queries"):
        _log("[stage 1/6: plan] fallback to default query decomposition", verbose)
        parsed = {
            "queries": [topic, f"{topic} benchmark", f"{topic} synthetic data"],
            "arxiv_categories": CS_DEFAULT_CATEGORIES if domain == "cs" else [],
            "dataset_queries": [topic] if (domain == "cs" and include_datasets) else [],
            "inclusion_criteria": [f"Directly studies {topic}", "Empirical, dataset, or methodological contribution"],
            "exclusion_criteria": ["Unrelated domain", "Pure position paper with no methods/data"],
            "subquestions": [
                f"What are the dominant methodologies for {topic}?",
                f"What datasets and benchmarks exist for {topic}?",
                f"What empirical trade-offs and scaling behaviors are established?",
                f"What failure modes and open research gaps remain?",
            ],
        }

    # Honor explicit CLI --categories if supplied
    if user_categories:
        parsed["arxiv_categories"] = user_categories
    elif domain != "cs":
        parsed["arxiv_categories"] = []

    if not include_datasets:
        parsed["dataset_queries"] = []

    parsed["queries"] = [str(q).strip() for q in (parsed.get("queries") or []) if str(q).strip()][:4]
    parsed["dataset_queries"] = [
        str(q).strip() for q in (parsed.get("dataset_queries") or []) if str(q).strip()
    ][:2]
    return parsed


def stage_retrieve_and_verify(
    plan: dict[str, Any],
    *,
    sources: list[str],
    year_from: int,
    per_page: int,
    expand_seeds: int,
    include_datasets: bool,
    email: str | None,
    use_cache: bool,
    workers: int,
    verbose: bool,
) -> dict[str, Any]:
    """Stage 2: Deterministic multi-source retrieval, deduplication, snowballing, and DOI checks."""
    from researchpilot.search import dedupe_papers, federated_search
    from researchpilot.sources.crossref import validate_doi
    from researchpilot.sources.huggingface import search_huggingface_datasets
    from researchpilot.sources.openalex import expand_dois

    queries = plan["queries"]
    categories = plan.get("arxiv_categories") or None
    ds_queries = plan.get("dataset_queries") or []

    _log(
        f"[stage 2/6: retrieve] {len(queries)} paper queries x {sources} + {len(ds_queries)} HF dataset queries",
        verbose,
    )

    gaps: list[str] = []
    all_papers: list[dict[str, Any]] = []
    all_datasets: list[dict[str, Any]] = []

    def _run_paper_query(q: str) -> dict[str, Any]:
        return federated_search(
            query=q,
            sources=sources,
            year_from=year_from,
            per_page=per_page,
            sort="relevance",
            email=email,
            use_cache=use_cache,
            categories=categories,
        )

    def _run_ds_query(q: str) -> dict[str, Any]:
        return search_huggingface_datasets(query=q, limit=10, sort="downloads", use_cache=use_cache)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, workers)) as ex:
        paper_futs = {ex.submit(_run_paper_query, q): q for q in queries}
        ds_futs = {ex.submit(_run_ds_query, q): q for q in ds_queries} if include_datasets else {}

        for fut in concurrent.futures.as_completed(paper_futs):
            q = paper_futs[fut]
            try:
                res = fut.result()
                all_papers.extend(res.get("papers") or [])
                gaps.extend(res.get("gaps") or [])
            except Exception as exc:
                gaps.append(f"search failed for {q!r}: {exc}")

        for fut in concurrent.futures.as_completed(ds_futs):
            q = ds_futs[fut]
            try:
                res = fut.result()
                all_datasets.extend(res.get("datasets") or [])
            except Exception as exc:
                gaps.append(f"hf dataset search failed for {q!r}: {exc}")

    raw_count = len(all_papers)
    deduped = dedupe_papers(all_papers)

    # Dedupe HF datasets by repo id and rank by downloads + likes
    seen_ds: dict[str, dict[str, Any]] = {}
    for ds in all_datasets:
        ds_id = str(ds.get("id") or "")
        if ds_id and ds_id not in seen_ds:
            seen_ds[ds_id] = ds
    unique_datasets = sorted(
        seen_ds.values(),
        key=lambda d: (d.get("downloads") or 0, d.get("likes") or 0),
        reverse=True,
    )[:15]

    # Citation snowballing from top multi-source / top-cited DOI seeds
    snowballed_count = 0
    if expand_seeds > 0 and deduped:
        seed_candidates = sorted(
            [p for p in deduped if p.get("doi") or p.get("arxiv_id")],
            key=lambda p: (
                len(p.get("sources") or []),
                p.get("cited_by_count") or 0,
                p.get("upvotes") or 0,
            ),
            reverse=True,
        )
        seed_ids: list[str] = []
        for p in seed_candidates:
            ident = p.get("doi") or (f"10.48550/arXiv.{p['arxiv_id_base']}" if p.get("arxiv_id_base") else None)
            if ident and ident not in seed_ids:
                seed_ids.append(ident)
            if len(seed_ids) >= expand_seeds:
                break

        if seed_ids:
            _log(f"[stage 2/6: snowball] expanding {len(seed_ids)} seed DOIs via OpenAlex", verbose)
            try:
                exp = expand_dois(
                    seed_ids,
                    direction="both",
                    per_page=8,
                    year_from=year_from,
                    email=email,
                    use_cache=use_cache,
                )
                rel = exp.get("related_papers") or []
                snowballed_count = len(rel)
                deduped = dedupe_papers(deduped + rel)
            except Exception as exc:
                gaps.append(f"citation expansion failed: {exc}")

    # Rank candidates by cross-source corroboration + citations + HF upvotes + recency
    def _rank_key(p: dict[str, Any]) -> tuple[int, int, int, int]:
        src_count = len(p.get("sources") or ([p.get("source")] if p.get("source") else []))
        cites = int(p.get("cited_by_count") or 0)
        upvotes = int(p.get("upvotes") or 0)
        year = int(p.get("year") or 0)
        has_abs = 1 if p.get("abstract") else 0
        return (src_count, has_abs, cites + upvotes * 10, year)

    deduped.sort(key=_rank_key, reverse=True)

    # Mechanical DOI + retraction verification on top 35 candidates with DOIs
    to_validate = [p for p in deduped[:35] if p.get("doi")]
    _log(f"[stage 2/6: verify-dois] validating {len(to_validate)} DOIs (retraction + citations)", verbose)
    retracted_count = 0

    def _check_one(p: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        try:
            return p, validate_doi(p["doi"], email=email, semantic=False, use_cache=use_cache)
        except Exception:
            return p, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, workers)) as ex:
        for p, val in ex.map(_check_one, to_validate):
            if not val:
                continue
            cr_meta = val.get("crossref_metadata") or {}
            is_ret = bool(cr_meta.get("retracted", False))
            p["retracted"] = is_ret
            p["risk_level"] = (val.get("citation_context") or {}).get("risk_level")
            p["verified_via"] = (val.get("paper") or {}).get("verified_via") or "CrossRef"
            val_cites = (val.get("paper") or {}).get("cited_by_count")
            if val_cites is None:
                val_cites = ((val.get("paper") or {}).get("citation_status") or {}).get("mentioning")
            if isinstance(val_cites, int) and (p.get("cited_by_count") is None or val_cites > p["cited_by_count"]):
                p["cited_by_count"] = val_cites
            if is_ret:
                retracted_count += 1
                p["decision"] = "reject"
                p["notes"] = "Mechanically rejected: retracted DOI."

    return {
        "raw_identified": raw_count + snowballed_count,
        "snowballed_count": snowballed_count,
        "retracted_auto_rejected": retracted_count,
        "papers": deduped,
        "datasets": unique_datasets,
        "gaps": gaps,
    }


def stage_screen_and_hydrate(
    topic: str,
    plan: dict[str, Any],
    paper_map: dict[str, dict[str, Any]],
    *,
    fulltext_limit: int,
    fulltext_chars: int,
    model: str | None,
    effort: str | None,
    work_dir: str,
    timeout: int,
    workers: int,
    use_cache: bool,
    disable_mcps: list[str],
    verbose: bool,
) -> dict[str, Any]:
    """Stage 3: Screen candidates via gemini-4-neon, then fetch arXiv HTML + OpenReview reviews."""
    from researchpilot.sources.arxiv import fetch_arxiv_paper_text
    from researchpilot.sources.huggingface import fetch_huggingface_paper
    from researchpilot.sources.openreview import fetch_openreview_reviews

    # Exclude mechanically retracted papers from screening consideration
    screenable_ids = [
        pid for pid, p in paper_map.items() if not p.get("retracted", False)
    ][:45]

    briefs = "\n\n".join(_format_candidate_brief(pid, paper_map[pid]) for pid in screenable_ids)
    prompt = _trim_to_utf8_bytes(
        f"""You are screening candidate academic papers for a rigorous research review.

Topic: {topic}
Inclusion criteria: {json.dumps(plan.get("inclusion_criteria") or [])}
Exclusion criteria: {json.dumps(plan.get("exclusion_criteria") or [])}
Sub-questions: {json.dumps(plan.get("subquestions") or [])}

Select the strongest, directly relevant papers (aim for 12-22 "keep" papers covering core methods,
datasets/benchmarks, evaluation, and recent advances), mark borderline/secondary ones "maybe", and
mark off-topic/tangential ones "reject". Also pick up to {fulltext_limit} "deep_read_ids" from your
"keep" list (strongly preferring papers that have an arXiv ID or OpenReview ID) for full-text reading.

Output ONLY a strict JSON object (no markdown fences, no prose):
{{
  "decisions": [
    {{"id": "P1", "decision": "keep"|"maybe"|"reject", "reason": "one concise sentence"}}
  ],
  "deep_read_ids": ["P1", "P2", ...]
}}

CANDIDATE PAPERS:
{briefs}
""",
        PROMPT_BYTES_MAX,
    )

    _log(f"[stage 3/6: screen] screening {len(screenable_ids)} candidates (model={model}, effort={effort})", verbose)
    text, status = fleet.run_copilot(
        prompt,
        deny_tools=DENY_TOOLS,
        add_dir=work_dir,
        timeout=timeout,
        model=model,
        effort=effort,
        validate=_is_json_dict,
        retries=1,
        label="screen",
        verbose=verbose,
        disable_builtin_mcps=True,
        disable_mcp_servers=disable_mcps,
    )

    parsed = extract_json(text) if status == fleet.OK else None
    decisions_map: dict[str, tuple[str, str]] = {}
    deep_read_ids: list[str] = []

    if isinstance(parsed, dict):
        for item in parsed.get("decisions") or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip().upper()
            dec = str(item.get("decision") or "").strip().lower()
            reason = str(item.get("reason") or "").strip()
            if pid in paper_map and dec in {"keep", "maybe", "reject"}:
                if paper_map[pid].get("retracted", False):
                    decisions_map[pid] = ("reject", "Mechanically rejected: retracted DOI.")
                else:
                    decisions_map[pid] = (dec, reason)
        for cid in parsed.get("deep_read_ids") or []:
            pid = str(cid).strip().upper()
            if pid in paper_map and not paper_map[pid].get("retracted", False) and pid not in deep_read_ids:
                deep_read_ids.append(pid)

    # Fallback if screening call failed or kept too few
    kept_ids = [pid for pid, (d, _) in decisions_map.items() if d == "keep"]
    if len(kept_ids) < 3:
        _log("[stage 3/6: screen] fallback heuristic: keeping top non-retracted papers", verbose)
        for pid in screenable_ids[:15]:
            decisions_map[pid] = ("keep", "Top-ranked candidate (screening fallback)")
        kept_ids = [pid for pid, (d, _) in decisions_map.items() if d == "keep"]

    # Apply screening decisions back to paper_map
    for pid, p in paper_map.items():
        if p.get("retracted", False):
            p["decision"] = "reject"
        elif pid in decisions_map:
            p["decision"], reason = decisions_map[pid]
            if reason:
                p["notes"] = reason

    # Ensure deep_read_ids are drawn from kept_ids and prefer papers with arXiv or OpenReview IDs
    deep_read_ids = [pid for pid in deep_read_ids if pid in kept_ids][:fulltext_limit]
    if len(deep_read_ids) < min(fulltext_limit, len(kept_ids)):
        for pid in kept_ids:
            if pid not in deep_read_ids and (paper_map[pid].get("arxiv_id") or paper_map[pid].get("openreview_id")):
                deep_read_ids.append(pid)
            if len(deep_read_ids) >= fulltext_limit:
                break

    # Hydrate full text (arXiv HTML) + OpenReview peer reviews in parallel
    _log(f"[stage 3/6: hydrate] fetching arXiv HTML / OpenReview reviews for {len(deep_read_ids)} papers", verbose)
    hydrated_html = 0
    hydrated_reviews = 0

    def _hydrate_one(
        pid: str,
    ) -> tuple[
        str,
        str | None,
        str | None,
        list[dict[str, Any]],
        list[dict[str, Any]],
        str | None,
        list[str],
    ]:
        p = paper_map[pid]
        ft_text: str | None = None
        ft_mode: str | None = None
        reviews: list[dict[str, Any]] = []
        meta_reviews: list[dict[str, Any]] = []
        resolved_or_id: str | None = p.get("openreview_id")
        linked_datasets: list[str] = list(p.get("linked_datasets") or [])
        ax_id = p.get("arxiv_id_base") or p.get("arxiv_id")
        if ax_id:
            try:
                res = fetch_arxiv_paper_text(ax_id, max_chars=fulltext_chars, use_cache=use_cache)
                if res.get("source_mode") == "arxiv_html" and res.get("text"):
                    ft_text = res["text"]
                    ft_mode = "arxiv_html"
            except Exception:
                pass
            try:
                hf_info = fetch_huggingface_paper(ax_id, use_cache=use_cache)
                for ds_ref in hf_info.get("linked_datasets") or []:
                    if ds_ref not in linked_datasets:
                        linked_datasets.append(ds_ref)
            except Exception:
                pass
        or_id = p.get("openreview_id")
        title = p.get("title")
        if or_id or title:
            try:
                rev_res = fetch_openreview_reviews(
                    forum_id=or_id,
                    title=title,
                    use_cache=use_cache,
                )
                reviews = rev_res.get("reviews") or []
                meta_reviews = rev_res.get("meta_reviews") or []
                if rev_res.get("forum_id") and (reviews or meta_reviews):
                    resolved_or_id = rev_res["forum_id"]
            except Exception:
                pass
        return pid, ft_text, ft_mode, reviews, meta_reviews, resolved_or_id, linked_datasets

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(2, workers)) as ex:
        for pid, ft_text, ft_mode, reviews, meta_reviews, resolved_or_id, linked_datasets in ex.map(
            _hydrate_one, deep_read_ids
        ):
            if ft_text:
                paper_map[pid]["_full_text"] = ft_text
                paper_map[pid]["_full_text_mode"] = ft_mode
                hydrated_html += 1
            if linked_datasets:
                paper_map[pid]["linked_datasets"] = linked_datasets
            if reviews or meta_reviews:
                if resolved_or_id and not paper_map[pid].get("openreview_id"):
                    paper_map[pid]["openreview_id"] = resolved_or_id
                paper_map[pid]["_openreview_reviews"] = reviews
                paper_map[pid]["_openreview_meta_reviews"] = meta_reviews
                hydrated_reviews += 1

    return {
        "kept_ids": kept_ids,
        "deep_read_ids": deep_read_ids,
        "hydrated_html": hydrated_html,
        "hydrated_reviews": hydrated_reviews,
        "screen_status": status,
    }


def stage_lenses(
    topic: str,
    plan: dict[str, Any],
    active_lenses: list[str],
    corpus_packet: str,
    *,
    model: str | None,
    effort: str | None,
    work_dir: str,
    timeout: int,
    workers: int,
    disable_mcps: list[str],
    verbose: bool,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Stage 4: Fan out parallel specialist lenses over the verified corpus packet."""
    _log(f"[stage 4/6: lenses] running {len(active_lenses)} lenses in parallel: {active_lenses}", verbose)

    def _make_job(lens_key: str):
        spec = LENS_SPECS[lens_key]

        def _run() -> tuple[str, list[dict[str, Any]], str]:
            prompt = _trim_to_utf8_bytes(
                f"""You are a specialist academic researcher running a focused analysis lens.

Topic: {topic}
Sub-questions: {json.dumps(plan.get("subquestions") or [])}
{spec["prompt"]}

STRICT EVIDENCE RULES:
1. Cite ONLY corpus IDs present below (P1..PN for papers, D1..DK for datasets). NEVER invent papers, numbers, or URLs.
2. Emit 5 to 8 high-signal atomic claims. Every claim MUST include a short verbatim quote or exact phrasing copied from the cited paper/dataset below.
3. Put exact numbers/scales/metrics in "quantitative_detail" ONLY when explicitly stated in the corpus; otherwise "".

Output ONLY a strict JSON object (no markdown fences, no prose):
{{
  "lens": "{lens_key}",
  "claims": [
    {{
      "claim": "Specific, falsifiable technical claim",
      "paper_ids": ["P1", "P2"],
      "quote": "short verbatim phrase from the corpus supporting this claim",
      "quantitative_detail": "exact metrics/scale if stated, else empty string",
      "methods_note": "brief method tag if relevant, else empty string",
      "limitation_note": "brief caveat/limitation if relevant, else empty string"
    }}
  ]
}}

VERIFIED CORPUS:
{corpus_packet}
""",
                PROMPT_BYTES_MAX,
            )
            text, status = fleet.run_copilot(
                prompt,
                deny_tools=DENY_TOOLS,
                add_dir=work_dir,
                timeout=timeout,
                model=model,
                effort=effort,
                validate=_is_json_dict,
                retries=1,
                label=f"lens:{lens_key}",
                verbose=verbose,
                disable_builtin_mcps=True,
                disable_mcp_servers=disable_mcps,
            )
            parsed = extract_json(text) if status == fleet.OK else None
            claims: list[dict[str, Any]] = []
            if isinstance(parsed, dict) and isinstance(parsed.get("claims"), list):
                for item in parsed["claims"]:
                    if isinstance(item, dict) and item.get("claim"):
                        c = dict(item)
                        c["lens"] = lens_key
                        claims.append(c)
            return lens_key, claims, status

        return _run

    raw_results = fleet.run_pool([_make_job(k) for k in active_lenses], workers=workers)
    all_claims: list[dict[str, Any]] = []
    lens_statuses: dict[str, str] = {}
    for idx, res in enumerate(raw_results):
        lens_key = active_lenses[idx]
        if res is None:
            lens_statuses[lens_key] = fleet.SPAWN_ERROR
            continue
        lk, claims, status = res
        lens_statuses[lk] = status
        all_claims.extend(claims)

    return all_claims, lens_statuses


def stage_verify_claims(
    topic: str,
    raw_claims: list[dict[str, Any]],
    paper_map: dict[str, dict[str, Any]],
    dataset_map: dict[str, dict[str, Any]],
    kept_ids: list[str],
    *,
    keep_threshold: int,
    max_verify: int,
    batch_size: int,
    skip_llm_verify: bool,
    model: str | None,
    effort: str | None,
    work_dir: str,
    timeout: int,
    workers: int,
    disable_mcps: list[str],
    verbose: bool,
) -> dict[str, Any]:
    """Stage 5: Mechanical citation/quote grounding + parallel adversarial claim verification."""
    deduped = _dedupe_claims(raw_claims)
    allowed_pids = set(kept_ids)

    mechanically_passed: list[dict[str, Any]] = []
    mechanically_dropped = 0
    for idx, cl in enumerate(deduped, start=1):
        mech = check_claim_mechanical_grounding(cl, paper_map, dataset_map, allowed_pids)
        if not mech["passed"]:
            mechanically_dropped += 1
            continue
        item = dict(cl)
        item["claim_id"] = f"C{idx}"
        item["paper_ids"] = mech["valid_paper_ids"] + mech["valid_dataset_ids"]
        item["valid_paper_ids"] = mech["valid_paper_ids"]
        item["valid_dataset_ids"] = mech["valid_dataset_ids"]
        item["mechanical"] = mech
        mechanically_passed.append(item)

    overflow = max(0, len(mechanically_passed) - max_verify)
    to_verify = mechanically_passed[:max_verify]

    if skip_llm_verify or not to_verify:
        for cl in to_verify:
            cl["verify"] = {"keep": True, "score": 80, "verdict_note": "LLM verification skipped"}
        return {
            "raw_count": len(raw_claims),
            "deduped_count": len(deduped),
            "mechanically_dropped": mechanically_dropped,
            "overflow": overflow,
            "verified_claims": to_verify,
            "caveated_claims": [],
            "rejected_claims": [],
            "verifier_statuses": [],
        }

    batches = [to_verify[i : i + max(1, batch_size)] for i in range(0, len(to_verify), max(1, batch_size))]
    _log(
        f"[stage 5/6: verify] verifying {len(to_verify)} claims in {len(batches)} adversarial batches "
        f"(model={model}, effort={effort})",
        verbose,
    )

    def _make_verify_job(batch_idx: int, batch: list[dict[str, Any]]):
        def _run() -> tuple[int, dict[str, dict[str, Any]], str]:
            # Inline ONLY the papers and datasets actually cited by this batch so verifier has full detail
            cited_pids: list[str] = []
            cited_dids: list[str] = []
            for cl in batch:
                for pid in cl["valid_paper_ids"]:
                    if pid not in cited_pids:
                        cited_pids.append(pid)
                for did in cl["valid_dataset_ids"]:
                    if did not in cited_dids:
                        cited_dids.append(did)

            per_paper_chars = max(3500, min(11_000, 72_000 // max(1, len(cited_pids))))
            ev_lines: list[str] = []
            for pid in cited_pids:
                p = paper_map[pid]
                part = _format_candidate_brief(pid, p)
                if p.get("_full_text"):
                    part += f"\nFull-text excerpt:\n{p['_full_text'][:per_paper_chars]}"
                if p.get("_openreview_reviews") or p.get("_openreview_meta_reviews"):
                    mr_bits = [
                        f"[meta decision={m.get('decision')}] {str(m.get('metareview') or '')[:220]}"
                        for m in (p.get("_openreview_meta_reviews") or [])[:1]
                    ]
                    rv_bits = [
                        f"[rating={r.get('rating')}] {str(r.get('weaknesses') or r.get('review') or r.get('summary') or '')[:300]}"
                        for r in (p.get("_openreview_reviews") or [])[:3]
                    ]
                    revs = " | ".join(b for b in (mr_bits + rv_bits) if b)
                    if revs:
                        part += f"\nOpenReview notes: {revs}"
                ev_lines.append(part)
            for did in cited_dids:
                ev_lines.append(_format_dataset_brief(did, dataset_map[did]))

            claims_json = json.dumps(
                [
                    {
                        "claim_id": c["claim_id"],
                        "lens": c.get("lens"),
                        "claim": c["claim"],
                        "paper_ids": c["paper_ids"],
                        "quote": c.get("quote") or "",
                        "quantitative_detail": c.get("quantitative_detail") or "",
                        "quote_overlap": c["mechanical"]["quote_overlap"],
                        "numbers_grounded": c["mechanical"]["numbers_grounded"],
                    }
                    for c in batch
                ],
                indent=2,
            )
            prompt = _trim_to_utf8_bytes(
                f"""You are an adversarial academic fact-checker. Your job is to TRY TO REFUTE each claim below
against the EXACT paper/dataset evidence provided.

Topic: {topic}

For every claim:
- Check whether the cited paper(s)/dataset(s) actually state this claim and exact numbers.
- Penalize overgeneralization, conflated benchmarks, misattributed metrics, or unstated caveats.
- Assign score 0-100:
  * 85-100: Directly and accurately supported by the cited text, numbers exact.
  * 75-84 : Supported with minor tightening (provide a tighter "revised_claim").
  * 55-74 : Partially supported or caveated — keep=false (surfaces as unconfirmed/caveated).
  * 0-54  : Unsupported, misattributed, or contradicted — keep=false (dropped).

Output ONLY a strict JSON object (no markdown fences, no prose):
{{
  "verdicts": [
    {{
      "claim_id": "C1",
      "keep": true|false,
      "score": 0,
      "revised_claim": "tightened accurate claim text (or original if already exact)",
      "verdict_note": "brief justification referencing the cited evidence"
    }}
  ]
}}

CLAIMS TO VERIFY:
{claims_json}

CITED EVIDENCE:
{chr(10).join(ev_lines)}
""",
                PROMPT_BYTES_MAX,
            )
            text, status = fleet.run_copilot(
                prompt,
                deny_tools=DENY_TOOLS,
                add_dir=work_dir,
                timeout=timeout,
                model=model,
                effort=effort,
                validate=_is_json_dict,
                retries=1,
                label=f"verify:b{batch_idx + 1}",
                verbose=verbose,
                disable_builtin_mcps=True,
                disable_mcp_servers=disable_mcps,
            )
            parsed = extract_json(text) if status == fleet.OK else None
            verdicts: dict[str, dict[str, Any]] = {}
            if isinstance(parsed, dict) and isinstance(parsed.get("verdicts"), list):
                for v in parsed["verdicts"]:
                    if isinstance(v, dict) and v.get("claim_id"):
                        verdicts[str(v["claim_id"]).strip()] = v
            return batch_idx, verdicts, status

        return _run

    batch_results = fleet.run_pool(
        [_make_verify_job(i, b) for i, b in enumerate(batches)],
        workers=workers,
    )

    all_verdicts: dict[str, dict[str, Any]] = {}
    verifier_statuses: list[str] = []
    for res in batch_results:
        if res is None:
            verifier_statuses.append(fleet.SPAWN_ERROR)
            continue
        _, vmap, st = res
        verifier_statuses.append(st)
        all_verdicts.update(vmap)

    verified_claims: list[dict[str, Any]] = []
    caveated_claims: list[dict[str, Any]] = []
    rejected_claims: list[dict[str, Any]] = []

    for cl in to_verify:
        v = all_verdicts.get(cl["claim_id"])
        if not v:
            cl["verify"] = {"keep": False, "score": 0, "verdict_note": "No verifier verdict returned"}
            rejected_claims.append(cl)
            continue
        raw_score = v.get("score")
        try:
            score = int(float(raw_score))
        except (TypeError, ValueError):
            score = 0
        keep_flag = bool(v.get("keep"))
        revised = str(v.get("revised_claim") or cl["claim"]).strip()
        note = str(v.get("verdict_note") or "").strip()
        cl["verify"] = {
            "keep": keep_flag,
            "score": score,
            "revised_claim": revised,
            "verdict_note": note,
        }
        # Deterministic Python keep gate
        if keep_flag and score >= keep_threshold:
            cl["claim"] = revised
            verified_claims.append(cl)
        elif score >= 55:
            cl["claim"] = revised
            caveated_claims.append(cl)
        else:
            rejected_claims.append(cl)

    verified_claims.sort(key=lambda c: c["verify"]["score"], reverse=True)
    caveated_claims.sort(key=lambda c: c["verify"]["score"], reverse=True)

    return {
        "raw_count": len(raw_claims),
        "deduped_count": len(deduped),
        "mechanically_dropped": mechanically_dropped,
        "overflow": overflow,
        "verified_claims": verified_claims,
        "caveated_claims": caveated_claims,
        "rejected_claims": rejected_claims,
        "verifier_statuses": verifier_statuses,
    }


def stage_synthesize(
    topic: str,
    plan: dict[str, Any],
    paper_map: dict[str, dict[str, Any]],
    dataset_map: dict[str, dict[str, Any]],
    kept_ids: list[str],
    verify_res: dict[str, Any],
    *,
    model: str | None,
    effort: str | None,
    work_dir: str,
    timeout: int,
    disable_mcps: list[str],
    verbose: bool,
) -> tuple[str, str]:
    """Stage 6: Synthesize a strictly grounded Markdown report from verified claims + corpus metadata."""
    ref_catalog_lines: list[str] = []
    for pid in kept_ids:
        p = paper_map[pid]
        authors = p.get("authors") or []
        if authors:
            raw_first = str(authors[0]).strip()
            first = raw_first.split(",", 1)[0].strip() if "," in raw_first else raw_first.split()[-1]
        else:
            first = "Unknown"
        cite_str = f"{first} et al., {p.get('year')}" if len(authors) > 1 else f"{first}, {p.get('year')}"
        id_str = []
        if p.get("doi"):
            id_str.append(f"DOI: {p['doi']}")
        if p.get("arxiv_id_base") or p.get("arxiv_id"):
            id_str.append(f"arXiv:{p.get('arxiv_id_base') or p.get('arxiv_id')}")
        venue = p.get("venue") or "preprint"
        cites = p.get("cited_by_count")
        cite_meta = f", citations={cites}" if cites is not None else ""
        ref_catalog_lines.append(
            f"- [{pid}] ({cite_str}) \"{p.get('title')}\" — {venue}{cite_meta} | {' ; '.join(id_str)}"
        )

    ds_catalog_lines = [_format_dataset_brief(did, ds) for did, ds in dataset_map.items()]

    verified_json = json.dumps(
        [
            {
                "id": c["claim_id"],
                "lenses": c.get("lenses") or [c.get("lens")],
                "score": c["verify"]["score"],
                "claim": c["claim"],
                "sources": c["paper_ids"],
                "quantitative_detail": c.get("quantitative_detail") or "",
                "limitation_note": c.get("limitation_note") or "",
            }
            for c in verify_res["verified_claims"]
        ],
        indent=2,
    )
    caveated_json = json.dumps(
        [
            {
                "id": c["claim_id"],
                "score": c["verify"]["score"],
                "claim": c["claim"],
                "sources": c["paper_ids"],
                "note": c["verify"]["verdict_note"],
            }
            for c in verify_res["caveated_claims"][:10]
        ],
        indent=2,
    )

    prompt = _trim_to_utf8_bytes(
        f"""You are writing a concise, publication-grade technical research synthesis in Markdown.

Topic: {topic}
Sub-questions to answer: {json.dumps(plan.get("subquestions") or [])}

ABSOLUTE GROUNDING RULES:
1. Synthesize ONLY from the VERIFIED CLAIMS and VERIFIED REFERENCE/DATASET CATALOGS below.
2. NEVER invent a paper, author, year, DOI, arXiv ID, dataset, or metric not present below.
3. For every citation in prose and tables, use the exact author-year citation from the catalog AND include its verified DOI or arXiv ID (e.g., `(Liu et al., 2024; arXiv:2406.18518)` or `(Patil et al., 2023; 10.48550/arXiv.2305.15334)`).
4. Structure the report with these exact sections:
   - `# Research Synthesis: {topic}`
   - `## Executive Summary` (3-5 crisp takeaways grounded in verified claims)
   - `## Methodology & Pipeline Taxonomy` (structured taxonomy + comparative Markdown table)
   - `## Datasets, Benchmarks & Open Artifacts` (papers + HuggingFace datasets table with scale/licenses/links)
   - `## Empirical Findings & Trade-offs` (quantitative takeaways strictly from verified claims)
   - `## Limitations, Failure Modes & Validity Threats`
   - `## Open Problems & Concrete Next Experiments`
   - `## Unconfirmed / Caveated Claims` (briefly list caveated claims if any, noting why they are caveated)
   - `## Verified Reference List` (clean bullet list of every cited paper with full title, venue, year, DOI / arXiv ID)

Output ONLY the Markdown document (no outer ```markdown fence).

VERIFIED CLAIMS ({len(verify_res["verified_claims"])}):
{verified_json}

CAVEATED CLAIMS ({len(verify_res["caveated_claims"])}):
{caveated_json}

VERIFIED PAPER CATALOG ({len(kept_ids)}):
{chr(10).join(ref_catalog_lines)}

VERIFIED HUGGINGFACE DATASETS ({len(ds_catalog_lines)}):
{chr(10).join(ds_catalog_lines) if ds_catalog_lines else "None"}
""",
        PROMPT_BYTES_MAX,
    )

    _log(f"[stage 6/6: synth] synthesizing report (model={model}, effort={effort})", verbose)
    text, status = fleet.run_copilot(
        prompt,
        deny_tools=DENY_TOOLS,
        add_dir=work_dir,
        timeout=timeout,
        model=model,
        effort=effort,
        validate=lambda t: len(t.strip()) > 300,
        retries=1,
        label="synth",
        verbose=verbose,
        disable_builtin_mcps=True,
        disable_mcp_servers=disable_mcps,
    )
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:markdown|md)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned, status


# ============================ CLI & Main Orchestrator ==========================================


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ultraresearch",
        description="Deterministic multi-agent academic research fleet for Copilot CLI (gemini-4-neon).",
    )
    parser.add_argument("topic", help="Research question or topic to investigate.")
    parser.add_argument(
        "--domain",
        choices=("cs", "general"),
        default="cs",
        help="Domain preset: 'cs' (ML/DL/Agents/Data) or 'general' (default: cs).",
    )
    parser.add_argument(
        "--sources",
        default=None,
        help="Comma-separated sources (default: 'cs' for cs domain, 'openalex,arxiv' for general).",
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated arXiv subject categories (e.g. cs.AI,cs.CL,cs.LG).",
    )
    parser.add_argument(
        "--year-from",
        type=int,
        default=None,
        help="Earliest publication year (default: 2022 for cs, 2000 for general).",
    )
    parser.add_argument(
        "--per-page",
        type=int,
        default=8,
        help="Results per query per source (default: 8).",
    )
    parser.add_argument(
        "--expand-seeds",
        type=int,
        default=4,
        help="Top seed DOIs for OpenAlex citation snowballing (default: 4, 0 to disable).",
    )
    parser.add_argument(
        "--fulltext-limit",
        type=int,
        default=8,
        help="Maximum kept papers to hydrate with arXiv HTML full text / OpenReview reviews (default: 8).",
    )
    parser.add_argument(
        "--fulltext-chars",
        type=int,
        default=16_000,
        help="Maximum characters fetched per arXiv HTML paper (default: 16000).",
    )
    parser.add_argument(
        "--no-datasets",
        action="store_true",
        help="Disable HuggingFace Datasets discovery.",
    )
    parser.add_argument(
        "--lenses",
        default=None,
        help="Comma-separated lens keys to run (default: domain lenses).",
    )
    parser.add_argument(
        "--skip-lenses",
        default=None,
        help="Comma-separated lens keys to skip.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Default Copilot CLI model for fleet stages (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--keep-threshold",
        type=int,
        default=75,
        help="Minimum verifier score (0-100) for a claim to be confirmed (default: 75).",
    )
    parser.add_argument(
        "--max-verify",
        type=int,
        default=45,
        help="Maximum unique claims sent to adversarial verification (default: 45).",
    )
    parser.add_argument(
        "--verify-batch-size",
        type=int,
        default=6,
        help="Claims verified per adversarial verifier call (default: 6; 1 for per-claim).",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip LLM adversarial verification (keeps mechanical ID/quote gate only).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=5,
        help="Parallel worker count for HTTP fetches and fleet calls (default: 5).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=240,
        help="Per-child `copilot -p` timeout in seconds (default: 240).",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Output directory for report.md, references.bib, thesis-memory.json, run.json.",
    )
    parser.add_argument(
        "--email",
        default=None,
        help="Contact email for OpenAlex/CrossRef polite pools (or RESEARCHPILOT_EMAIL).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass ResearchPilot on-disk HTTP cache.",
    )
    parser.add_argument(
        "--strict-audit",
        action="store_true",
        help="Exit 1 if post-synthesis audit finds retracted or rejected citations.",
    )
    parser.add_argument(
        "--researchpilot-repo",
        default=None,
        help="Path to ResearchPilot-Skills repository (auto-detected if omitted).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned configuration, sources, lenses, and call budget without running.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Emit stage progress logs to stderr.",
    )
    return parser


def resolve_lenses(domain: str, include_str: str | None, skip_str: str | None) -> list[str]:
    if include_str:
        lenses = [k.strip() for k in include_str.split(",") if k.strip()]
        invalid = [k for k in lenses if k not in LENS_SPECS]
        if invalid:
            raise ValueError(f"Unknown lens key(s): {invalid}. Available: {sorted(LENS_SPECS)}")
    else:
        lenses = [k for k, spec in LENS_SPECS.items() if domain in spec["domains"]]

    if skip_str:
        skip = {k.strip() for k in skip_str.split(",") if k.strip()}
        lenses = [k for k in lenses if k not in skip]
    if not lenses:
        raise ValueError("At least one lens must be active.")
    return lenses


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    rp_repo = bootstrap_researchpilot(args.researchpilot_repo)
    if rp_repo is None:
        print(
            "Error: Could not locate the `researchpilot` package. Pass --researchpilot-repo "
            "or register it via `python3 -m researchpilot install-ide --target copilot --apply`.",
            file=sys.stderr,
        )
        return 2

    try:
        models, efforts = resolve_stage_config(default_model=args.model)
        active_lenses = resolve_lenses(args.domain, args.lenses, args.skip_lenses)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    sources_str = args.sources or ("cs" if args.domain == "cs" else "openalex,arxiv")
    sources = [s.strip() for s in sources_str.split(",") if s.strip()]
    year_from = args.year_from if args.year_from is not None else (2022 if args.domain == "cs" else 2000)
    include_datasets = (args.domain == "cs") and (not args.no_datasets)
    user_categories = (
        [c.strip() for c in args.categories.split(",") if c.strip()] if args.categories else None
    )
    out_dir = Path(
        args.out_dir or f"/tmp/ultraresearch-{_slugify(args.topic)}"
    ).expanduser().resolve()

    if args.dry_run:
        est_calls = {
            "plan": 1,
            "screen": 1,
            "lenses": len(active_lenses),
            "verify_batches_est": 0 if args.no_verify else max(1, (len(active_lenses) * 6) // max(1, args.verify_batch_size)),
            "synth": 1,
        }
        preview = {
            "version": __version__,
            "topic": args.topic,
            "domain": args.domain,
            "researchpilot_repo": str(rp_repo),
            "out_dir": str(out_dir),
            "sources": sources,
            "year_from": year_from,
            "include_datasets": include_datasets,
            "categories": user_categories or "auto (planner)",
            "active_lenses": active_lenses,
            "stage_models": models,
            "stage_efforts": efforts,
            "estimated_copilot_calls": est_calls,
            "total_estimated_calls": sum(est_calls.values()),
        }
        print(json.dumps(preview, indent=2))
        return 0

    from researchpilot.audit import audit_draft
    from researchpilot.exporters import export_bibtex, export_evidence_matrix
    from researchpilot.memory import add_metadata, add_papers, annotate_paper, get_summary, init_memory, load_memory, set_decision

    out_dir.mkdir(parents=True, exist_ok=True)
    disable_mcps = discover_user_mcp_servers()
    work_dir = tempfile.mkdtemp(prefix="ultraresearch-work-")

    try:
        # Stage 1: Plan
        plan = stage_plan(
            args.topic,
            args.domain,
            user_categories,
            include_datasets,
            model=models["plan"],
            effort=efforts["plan"],
            work_dir=work_dir,
            timeout=args.timeout,
            disable_mcps=disable_mcps,
            verbose=args.verbose,
        )

        # Stage 2: Retrieve, snowball, and verify DOIs
        ret = stage_retrieve_and_verify(
            plan,
            sources=sources,
            year_from=year_from,
            per_page=args.per_page,
            expand_seeds=args.expand_seeds,
            include_datasets=include_datasets,
            email=args.email,
            use_cache=not args.no_cache,
            workers=args.workers,
            verbose=args.verbose,
        )
        papers = ret["papers"]
        datasets = ret["datasets"]

        if not papers:
            print(
                f"# RESEARCH INCONCLUSIVE: {args.topic}\n\n"
                f"Zero papers retrieved from {sources}. Gaps: {ret['gaps']}\n"
            )
            return 2

        # Persist initial candidates into thesis-memory.json
        mem_path = out_dir / "thesis-memory.json"
        init_memory(mem_path, topic=args.topic, overwrite=True)
        add_papers(mem_path, papers)
        add_metadata(
            mem_path,
            keywords=plan.get("queries") or [],
            open_questions=plan.get("subquestions") or [],
        )

        paper_map, dataset_map = assign_corpus_ids(papers, datasets)

        # Stage 3: Screen & hydrate full text + OpenReview reviews
        scr = stage_screen_and_hydrate(
            args.topic,
            plan,
            paper_map,
            fulltext_limit=args.fulltext_limit,
            fulltext_chars=args.fulltext_chars,
            model=models["screen"],
            effort=efforts["screen"],
            work_dir=work_dir,
            timeout=args.timeout,
            workers=args.workers,
            use_cache=not args.no_cache,
            disable_mcps=disable_mcps,
            verbose=args.verbose,
        )
        kept_ids = scr["kept_ids"]

        # Persist screening decisions into thesis-memory.json
        for pid, p in paper_map.items():
            ident = p.get("doi") or p.get("arxiv_id") or p.get("title")
            if not ident:
                continue
            try:
                set_decision(mem_path, ident, p.get("decision") or "maybe", notes=p.get("notes") or None)
            except KeyError:
                pass

        # Build shared evidence packet for all lenses
        corpus_packet = build_corpus_packet(kept_ids, paper_map, dataset_map)

        # Stage 4: Parallel specialist lenses
        raw_claims, lens_statuses = stage_lenses(
            args.topic,
            plan,
            active_lenses,
            corpus_packet,
            model=models["lens"],
            effort=efforts["lens"],
            work_dir=work_dir,
            timeout=args.timeout,
            workers=args.workers,
            disable_mcps=disable_mcps,
            verbose=args.verbose,
        )
        ok_lenses = sum(1 for st in lens_statuses.values() if st == fleet.OK)
        if ok_lenses == 0 or not raw_claims:
            print(
                f"# RESEARCH INCONCLUSIVE: {args.topic}\n\n"
                f"All specialist lenses failed or returned zero claims: {lens_statuses}\n"
            )
            return 2

        # Stage 5: Mechanical gate + Adversarial verification
        verify_res = stage_verify_claims(
            args.topic,
            raw_claims,
            paper_map,
            dataset_map,
            kept_ids,
            keep_threshold=args.keep_threshold,
            max_verify=args.max_verify,
            batch_size=args.verify_batch_size,
            skip_llm_verify=args.no_verify,
            model=models["verify"],
            effort=efforts["verify"],
            work_dir=work_dir,
            timeout=args.timeout,
            workers=args.workers,
            disable_mcps=disable_mcps,
            verbose=args.verbose,
        )
        if not args.no_verify and verify_res["verifier_statuses"]:
            ok_ver = sum(1 for st in verify_res["verifier_statuses"] if st == fleet.OK)
            if ok_ver == 0:
                print(
                    f"# RESEARCH INCONCLUSIVE: {args.topic}\n\n"
                    f"Every adversarial verifier batch failed: {verify_res['verifier_statuses']}\n"
                )
                return 2

        # Persist verified claims/methods/limitations into thesis-memory.json
        for cl in verify_res["verified_claims"]:
            for pid in cl.get("valid_paper_ids") or []:
                p = paper_map.get(pid)
                if not p:
                    continue
                ident = p.get("doi") or p.get("arxiv_id") or p.get("title")
                if not ident:
                    continue
                try:
                    annotate_paper(
                        mem_path,
                        ident,
                        claims=[cl["claim"]],
                        methods=[cl["methods_note"]] if cl.get("methods_note") else None,
                        limitations=[cl["limitation_note"]] if cl.get("limitation_note") else None,
                        venue=p.get("venue"),
                    )
                except KeyError:
                    pass

        # Stage 6: Synthesize grounded Markdown report
        report_md, synth_status = stage_synthesize(
            args.topic,
            plan,
            paper_map,
            dataset_map,
            kept_ids,
            verify_res,
            model=models["synth"],
            effort=efforts["synth"],
            work_dir=work_dir,
            timeout=args.timeout,
            disable_mcps=disable_mcps,
            verbose=args.verbose,
        )
        if synth_status != fleet.OK or not report_md:
            print(
                f"# RESEARCH INCONCLUSIVE: {args.topic}\n\n"
                f"Synthesis stage failed (status={synth_status}).\n"
            )
            return 2

        # Mechanical Post-Synthesis Citation & Integrity Audit Gate
        _log("[stage 6/6: audit] running mechanical citation & retraction audit on synthesized report", args.verbose)
        memory_obj = load_memory(mem_path)
        audit_report = audit_draft(
            report_md,
            memory=memory_obj,
            verify_online=True,
            email=args.email,
            semantic=False,
            use_cache=not args.no_cache,
        )
        mem_summary = get_summary(memory_obj)
        a_sum = audit_report["summary"]

        elapsed = round(time.monotonic() - t0, 1)
        audit_footer = (
            "\n\n---\n\n"
            "## Mechanical Citation & Integrity Audit\n\n"
            f"- **Pipeline runtime**: {elapsed}s | **Model**: `{args.model}` | **Sources**: `{','.join(sources)}`\n"
            f"- **PRISMA Screening**: {ret['raw_identified']} identified "
            f"(+{ret['snowballed_count']} snowballed) → {mem_summary['total_unique']} unique → "
            f"**{mem_summary['accepted_count']} kept**, {mem_summary['maybe_count']} maybe, "
            f"{mem_summary['rejected_count']} rejected ({ret['retracted_auto_rejected']} auto-rejected retracted)\n"
            f"- **Deep reading**: {scr['hydrated_html']} full-text arXiv HTML papers + "
            f"{scr['hydrated_reviews']} OpenReview peer-review threads + {len(datasets)} HuggingFace datasets\n"
            f"- **Adversarial claim verification**: {verify_res['raw_count']} raw → "
            f"{verify_res['deduped_count']} unique → {verify_res['mechanically_dropped']} mechanically dropped → "
            f"**{len(verify_res['verified_claims'])} verified (score ≥ {args.keep_threshold})**, "
            f"{len(verify_res['caveated_claims'])} caveated, {len(verify_res['rejected_claims'])} rejected\n"
            f"- **Post-synthesis `audit_draft` gate**: {a_sum['total_dois']} DOIs, "
            f"{a_sum.get('total_arxiv_ids', 0)} arXiv IDs, {a_sum['total_author_year']} author-year citations | "
            f"**Retracted cited: {a_sum['retracted_count']}** | "
            f"**High-risk DOIs: {a_sum['high_risk_count']}** | "
            f"**Untracked citations: {a_sum['untracked_count']}**\n"
        )
        if ret["gaps"]:
            audit_footer += f"- **Source coverage notes**: {'; '.join(ret['gaps'][:5])}\n"
        if audit_report["flags"]:
            flag_lines = [
                f"  - `[{f['severity']}] {f['type']}` on `{f['target']}`: {f['message']}"
                for f in audit_report["flags"][:10]
            ]
            audit_footer += "- **Audit flags**:\n" + "\n".join(flag_lines) + "\n"

        full_report = report_md + audit_footer

        # Export all artifacts
        (out_dir / "report.md").write_text(full_report, encoding="utf-8")
        (out_dir / "references.bib").write_text(
            export_bibtex(memory_obj, only_accepted=True), encoding="utf-8"
        )
        (out_dir / "evidence-matrix.md").write_text(
            export_evidence_matrix(memory_obj, only_accepted=True), encoding="utf-8"
        )
        run_meta = {
            "status": "ok",
            "version": __version__,
            "topic": args.topic,
            "elapsed_seconds": elapsed,
            "model": args.model,
            "sources": sources,
            "plan": plan,
            "retrieval": {
                "raw_identified": ret["raw_identified"],
                "snowballed_count": ret["snowballed_count"],
                "unique_papers": len(papers),
                "datasets_found": len(datasets),
                "retracted_auto_rejected": ret["retracted_auto_rejected"],
                "gaps": ret["gaps"],
            },
            "screening": {
                "kept_count": len(kept_ids),
                "hydrated_html": scr["hydrated_html"],
                "hydrated_reviews": scr["hydrated_reviews"],
                "memory_summary": mem_summary,
            },
            "lenses": {
                "active": active_lenses,
                "statuses": lens_statuses,
            },
            "verification": {
                "raw_claims": verify_res["raw_count"],
                "deduped_claims": verify_res["deduped_count"],
                "mechanically_dropped": verify_res["mechanically_dropped"],
                "overflow": verify_res["overflow"],
                "verified_count": len(verify_res["verified_claims"]),
                "caveated_count": len(verify_res["caveated_claims"]),
                "rejected_count": len(verify_res["rejected_claims"]),
                "verifier_statuses": verify_res["verifier_statuses"],
            },
            "audit": audit_report,
            "artifacts": {
                "report": str(out_dir / "report.md"),
                "bibtex": str(out_dir / "references.bib"),
                "evidence_matrix": str(out_dir / "evidence-matrix.md"),
                "memory": str(mem_path),
            },
        }
        (out_dir / "run.json").write_text(json.dumps(run_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        print(full_report)

        if args.strict_audit and (
            a_sum["retracted_count"] > 0
            or any(f["type"] in {"rejected_in_memory", "doi_verification_failed"} for f in audit_report["flags"])
        ):
            return 1
        return 0
    finally:
        # Clean up scratch directory
        try:
            import shutil
            shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
