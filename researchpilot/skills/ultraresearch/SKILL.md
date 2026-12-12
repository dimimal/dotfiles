---
name: ultraresearch
description: >-
  Deterministic multi-agent academic LITERATURE RESEARCH fleet for Copilot CLI (tuned for
  gemini-4-neon): plans queries, retrieves real papers and datasets across OpenAlex, arXiv
  (with HTML full text), HuggingFace Papers/Datasets, OpenReview peer reviews, and Semantic
  Scholar, verifies every DOI against retractions (CrossRef + OpenAlex/DataCite fallback),
  analyzes through parallel specialist lenses (taxonomy, datasets, empirics, critique, gaps),
  adversarially verifies claims against verbatim paper text, and audits the final report for
  untracked or retracted citations. Trigger on "ultraresearch", "deep literature review",
  "survey papers on", "research state of the art", or "verified academic research with citations".
metadata:
  version: 1.0.0-copilot
  default_model: gemini-4-neon
---

# ultraresearch — deterministic multi-agent academic research fleet

Runs a 6-stage grounded literature review driven by Python (`scripts/ultraresearch.py`) over
**ResearchPilot** academic APIs and parallel headless `copilot -p` (`gemini-4-neon`) children.
Python owns every external API call, retraction check, keep/drop claim gate, `thesis-memory.json`
update, and post-synthesis citation audit. Children run read-only with heavy MCP servers disabled
(`--disable-builtin-mcps`) so startup stays fast and reasoning stays anchored to retrieved evidence.

Consult `references/design.md` for architecture, stage env vars, and keep-gate thresholds.
Consult `references/sources.md` for source strengths and CS/ML/Agents/Data query guidance.

## Pipeline

1. **Plan** (`plan`, 1 call, effort `low`): expands the topic into 3–5 complementary search queries,
   arXiv `cs.*` categories, HuggingFace Dataset queries, screening criteria, and active lenses.
2. **Retrieve, Snowball & Verify** (Python, parallel HTTP): queries OpenAlex + arXiv + HuggingFace
   Papers + OpenReview (plus HuggingFace Datasets), deduplicates across DOI/arXiv/title aliases,
   expands top seed citations (`forward` + `backward`), and validates DOIs (CrossRef with
   OpenAlex/DataCite fallback for `10.48550/arXiv.*`). Retracted papers are rejected mechanically
   before screening.
3. **Screen & Read Full Text** (`screen`, 1 call, effort `medium` + Python HTML/OpenReview fetch):
   screens candidates into `keep`/`maybe`/`reject`, records decisions in `thesis-memory.json`,
   and hydrates the top `--fulltext-limit` kept papers with arXiv HTML full text and OpenReview
   peer-review threads.
4. **Specialist Lenses** (`lens`, parallel calls, effort `medium`): fans out independent lenses
   (`taxonomy`, `datasets`, `empirics`, `critique`, `gaps`) over the exact same verified corpus.
   Every emitted claim cites explicit corpus IDs (`P1..PN`, `D1..DK`) and verbatim excerpts.
5. **Adversarial Claim Verification** (`verify`, Python gate + parallel calls, effort `high`):
   mechanically drops claims citing missing, rejected, or retracted papers and checks verbatim
   quotes against the corpus; then an adversarial verifier tests each claim for overgeneralization,
   misattributed metrics, or ignored caveats. Claims enter the synthesis iff `keep == true` and
   `score >= --keep-threshold` (default 75). Verified claims/methods/limitations are persisted via
   `annotate_paper`.
6. **Grounded Synthesis & Citation Audit** (`synth`, 1 call, effort `high` + Python `audit_draft`):
   writes `report.md` from verified claims only, runs `researchpilot.audit.audit_draft` online
   over the generated Markdown, appends a **Mechanical Citation & Integrity Audit** block, and
   writes `references.bib`, `evidence-matrix.md`, `thesis-memory.json`, and `run.json`.

## How to run it

Launch the driver in an **async** bash shell for real runs (takes 1–4 minutes depending on
`--fulltext-limit` and `--workers`); run `--dry-run` synchronously first to confirm sources,
lenses, and call budget.

```bash
S=~/.copilot/skills/ultraresearch/scripts

# Preview sources, lenses, and planned calls (spawns nothing)
python3 $S/ultraresearch.py "dataset generation for tool calling" --dry-run

# Full CS/ML/Agents/Data research run with gemini-4-neon
python3 $S/ultraresearch.py "dataset generation for tool calling" \
  --out-dir /tmp/ultraresearch-tool-calling \
  --model gemini-4-neon \
  --sources cs \
  --year-from 2023 \
  --verbose

# General academic topic (non-CS; disables HF datasets and broadens OpenAlex)
python3 $S/ultraresearch.py "spaced repetition and retrieval practice meta-analysis" \
  --domain general --sources openalex,arxiv --year-from 2005 --no-datasets --verbose
```

## Key flags & environment overrides

- `--sources`: `cs` (default: `openalex,arxiv,huggingface,openreview`), `all` (+ `semanticscholar`),
  or comma-separated list.
- `--categories`: arXiv category filter (e.g. `cs.AI,cs.CL,cs.LG`; inferred by planner if omitted).
- `--year-from N`: earliest publication year (default `2022` for `cs`, `2000` for `general`).
- `--per-page N`: results per query per source (default `8`).
- `--expand-seeds N`: top seeds for bidirectional OpenAlex citation snowballing (default `4`).
- `--fulltext-limit N` / `--fulltext-chars N`: arXiv HTML + OpenReview deep-read budget
  (defaults `8` papers, `16000` chars each).
- `--lenses a,b` / `--skip-lenses x`: customize active lenses (`taxonomy,datasets,empirics,critique,gaps`).
- `--model ID`: default `gemini-4-neon`. Per-stage overrides:
  `ULTRARESEARCH_MODEL_{PLAN,SCREEN,LENS,VERIFY,SYNTH}` and
  `ULTRARESEARCH_EFFORT_{PLAN,SCREEN,LENS,VERIFY,SYNTH}` (`low|medium|high|xhigh|inherit`).
- `--workers N` (default `5`), `--timeout S` (default `240`), `--keep-threshold N` (default `75`).
- `--researchpilot-repo PATH`: explicit path to `ResearchPilot-Skills` (auto-detected from
  `PYTHONPATH`, `~/.copilot/mcp-config.json`, or `RESEARCHPILOT_REPO`).

## Completion criteria

Before presenting results to the user, verify every check on `<out-dir>`:
1. `run.json` shows `status == "ok"` (an exit code `2` / `RESEARCH INCONCLUSIVE` means the fleet
   failed to retrieve or verify evidence — diagnose and rerun rather than summarizing).
2. `audit.summary.retracted_count == 0` and `audit.summary.rejected_cited_count == 0`.
3. `report.md`, `references.bib`, `evidence-matrix.md`, and `thesis-memory.json` all exist and are
   non-empty.
4. Present the synthesized findings alongside the PRISMA screening counts, verified DOIs/arXiv IDs,
   top HuggingFace datasets (if applicable), and any coverage warnings or unconfirmed claims.
