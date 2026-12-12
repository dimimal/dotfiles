# ultraresearch — architecture & gemini-4-neon tuning

## Core principle: Python owns facts; the fleet owns reasoning

Single-pass LLM literature reviews fail in three predictable ways:
1. **Citation hallucination** — invented DOIs, arXiv IDs, venues, or citation counts.
2. **Shallow abstract-only synthesis** — missing dataset scales, filtering heuristics, or failure modes
   buried inside methods/experiments sections and peer reviews.
3. **Retraction & cherry-picking blindness** — citing retracted or rejected papers and repeating
   unverified headline claims without counter-evidence.

`ultraresearch` separates deterministic retrieval/verification (Python via `researchpilot`) from
parallel multi-lens analysis (`copilot -p` children running `gemini-4-neon`):

- **Zero API calls inside LLM children.** Children run with `--disable-builtin-mcps`,
  `--disable-mcp-server azure-mcp`, `--disable-mcp-server researchpilot`, and
  `--deny-tool apply_patch --deny-tool bash --deny-tool shell --deny-tool task`. Startup takes ~2s
  instead of spinning up MCP servers, and children can only analyze the verified evidence packet
  inlined in their prompt.
- **Full-text hydration exploiting `gemini-4-neon` context.** Because `gemini-4-neon` supports long
  context cleanly and rapidly, `ultraresearch` fetches real arXiv LaTeXML HTML full text (stripped of
  arXiv banners and reference lists, up to `--fulltext-chars` per paper) AND OpenReview public peer
  reviews/meta-reviews for the top kept papers, passing identical evidence packets to all 5 lenses.
- **Dual verification gate (mechanical + adversarial).**
  1. Mechanical check drops any claim referencing unknown, rejected, or retracted `P#`/`D#` IDs and
     computes lexical overlap between each claim's quoted snippet and the cited paper's text.
  2. Adversarial verifier (`effort: high`) actively tries to refute each claim against the cited
     paper's text (flagging misattributed numbers, conflated benchmarks, or unstated caveats) and
     scores `0–100`.
  3. Python enforces `keep == True and score >= keep_threshold` (default `75`). Claims in
     `[55, keep_threshold)` are preserved transparently in an **Unconfirmed / Caveated Claims**
     section instead of silently entering main conclusions.
- **Post-synthesis `audit_draft` gate.** Even though the synthesizer only receives verified claims,
  Python runs `researchpilot.audit.audit_draft(..., memory=memory, verify_online=True)` on the final
  Markdown to verify every emitted DOI, arXiv ID, and author-year citation mechanically.

## Default stage model & reasoning-effort tiers

| Stage | Default model | Default effort | Role |
|---|---|---|---|
| `plan` | `gemini-4-neon` | `low` | Query expansion, arXiv categories, HF dataset queries, screening rubric |
| `screen` | `gemini-4-neon` | `medium` | Candidate screening (`keep`/`maybe`/`reject`) + deep-read selection |
| `lens` | `gemini-4-neon` | `medium` | 5 parallel specialist lenses (`taxonomy`, `datasets`, `empirics`, `critique`, `gaps`) |
| `verify` | `gemini-4-neon` | `high` | Adversarial refutation + claim tightening + 0–100 scoring |
| `synth` | `gemini-4-neon` | `high` | Structured report grounded strictly in verified claims + corpus table |

Override any stage via environment variables:
- `ULTRARESEARCH_MODEL_PLAN`, `ULTRARESEARCH_MODEL_SCREEN`, `ULTRARESEARCH_MODEL_LENS`,
  `ULTRARESEARCH_MODEL_VERIFY`, `ULTRARESEARCH_MODEL_SYNTH`
- `ULTRARESEARCH_EFFORT_PLAN`, `ULTRARESEARCH_EFFORT_SCREEN`, `ULTRARESEARCH_EFFORT_LENS`,
  `ULTRARESEARCH_EFFORT_VERIFY`, `ULTRARESEARCH_EFFORT_SYNTH`

## Exit codes

- `0`: completed with grounded synthesis and clean citation audit.
- `1`: completed, but `--strict-audit` detected retracted/rejected citations or unverified DOIs.
- `2`: `RESEARCH INCONCLUSIVE` (0 papers retrieved, all lenses failed, or invalid configuration).
