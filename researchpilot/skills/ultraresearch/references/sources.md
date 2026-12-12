# Academic source matrix for CS / ML / Deep Learning / Agents / Data research

| Source | Auth | Best for | Known gaps / gotchas |
|---|---|---|---|
| **OpenAlex** (`openalex`) | Free (`RESEARCHPILOT_EMAIL` polite pool; optional `OPENALEX_API_KEY`) | Cross-venue recall (NeurIPS/ICML/ICLR/ACL/EMNLP/arXiv/journals), citation counts, bidirectional citation graph (`expand_dois`), retraction flags (`is_retracted`), DataCite/arXiv DOI verification fallback | `type:article` excludes conference papers & preprints — `researchpilot` leaves `work_types` unrestricted by default; `relevance` maps to `relevance_score:desc` |
| **arXiv** (`arxiv`) | Free, zero-auth | Bleeding-edge ML/DL/Agents preprints, category scoping (`cs.AI`, `cs.CL`, `cs.LG`, `cs.SE`, `cs.DB`, `cs.CV`, `cs.RO`), **free HTML full text** (`https://arxiv.org/html/<id>`) | Space-separated `all:` queries default to `OR` — `researchpilot` tokenizes into `AND` + `submittedDate` range filtering; pre-2023 papers may lack HTML and fall back to Atom abstract |
| **HuggingFace Papers** (`huggingface`) | Free, zero-auth | High-signal ML/AI/Agents papers curated by practitioners, community upvotes, linked GitHub repos, linked HF datasets & models (`fetch_huggingface_paper`), AI keywords/summaries | Curated subset (biased toward recent trending AI papers); always pair with OpenAlex + arXiv for complete recall |
| **HuggingFace Datasets** (`datasets`) | Free, zero-auth | Actual downloadable training/eval corpora with `full=true` descriptions, `cardData` (size/task/language/configs), download counts, likes, licenses, linked arXiv IDs, plus single-repo detail inspection (`--id` / `dataset_id`) | Metadata quality varies; inspect dataset cards/licenses before recommending for commercial training |
| **OpenReview API v2** (`openreview`) | Free, zero-auth (optional `OPENREVIEW_TOKEN`) | Peer-reviewed ML/AI venues (ICLR, NeurIPS, ICML, COLM, TMLR, ACL ARR), reviewed-submission prioritization over DBLP stubs, acceptance/withdrawn status, **verbatim reviewer strengths, weaknesses, ratings, and meta-reviews** | `/notes?forum=` returns HTTP 403 Turnstile challenge without `OPENREVIEW_TOKEN`; `researchpilot` automatically falls back zero-auth to `/notes/search` by paper `title` and parses both ICLR & NeurIPS/ICML schemas |
| **CrossRef + DataCite** (`validate`) | Free (`RESEARCHPILOT_EMAIL` polite pool) | Publisher DOI verification, authoritative retraction checks (`updated-by`, `update-to`, `relation.is-retracted-by`) | CrossRef returns HTTP 404 for DataCite DOIs (`10.48550/arXiv.*`, Zenodo); `researchpilot` falls back automatically to OpenAlex then DataCite |
| **Semantic Scholar** (`semanticscholar`) | Optional `S2_API_KEY` | Influential citation counts, CS-rich semantic relevance, TL;DRs | Anonymous pool is aggressively rate-limited (HTTP 429); opt-in via `--sources all` or with `S2_API_KEY` |
| **Unpaywall** (`open-access`) | Free (`RESEARCHPILOT_EMAIL` required) | Legal open-access PDF & license discovery for publisher DOIs | Requires contact email; unnecessary for arXiv papers (PDF URL already known) |

## Recommended presets

- **Agents / ML / Deep Learning / Data / CS** (`--domain cs`, default): `--sources cs`
  (`openalex,arxiv,huggingface,openreview`) + `--include-datasets` + arXiv categories
  (`cs.AI,cs.CL,cs.LG` plus domain-specific `cs.SE`, `cs.DB`, `cs.CV`, `cs.RO`).
- **General / interdisciplinary / biomedical / social sciences** (`--domain general`):
  `--sources openalex,arxiv` + `--no-datasets` + broader `--year-from 2000`.
