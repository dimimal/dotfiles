# ResearchPilot (Dotfiles Bundle)

Self-contained packaging of the **ResearchPilot v2** stdlib-only academic research engine & MCP server together with the **`ultraresearch`** multi-agent Copilot CLI skill.

## Origin & Attribution

This bundle is **adapted and extended** from the open-source MIT-licensed project **[JosephElvisMaman1/ResearchPilot-Skills](https://github.com/JosephElvisMaman1/ResearchPilot-Skills)** (base commit `469312b`).

Key alterations and additions in this dotfiles packaging:
- **Dotfiles packaging & installer**: Bundled into `researchpilot/` with an idempotent `setup.sh` (`--dry-run`, `--check`, `--uninstall`, `--with-methodological-skills`) and `just` recipes (`just install-researchpilot`, `just check-researchpilot`).
- **Extended CS/ML research integrations**: Added arXiv HTML full-text reading, HuggingFace Papers & Datasets search/card inspection, OpenReview API v2 zero-auth peer reviews with title-search fallback, and DataCite/arXiv DOI fallback.
- **Copilot CLI `ultraresearch` fleet**: Added the deterministic 6-stage multi-agent Copilot CLI literature-review skill (`skills/ultraresearch/`) alongside the upstream 9 methodological skills (`plugin/skills/`).

## What's Included

- **`researchpilot/`** — Zero-dependency Python 3.9+ library, CLI, and stdio JSON-RPC 2.0 MCP server covering:
  - **OpenAlex** (federated search, bidirectional citation snowballing, retraction checks, DataCite/arXiv DOI fallback)
  - **arXiv** (category-scoped search + LaTeXML HTML full-text reading)
  - **HuggingFace Papers & Datasets** (curated ML papers, linked repos/models/datasets, dataset search & full card inspection)
  - **OpenReview API v2** (zero-auth peer reviews & meta-reviews with automatic title-search fallback)
  - **CrossRef + DataCite** (authoritative DOI & retraction verification)
  - **Semantic Scholar** (optional influential citation enrichment)
  - **Unpaywall** (legal open-access PDF discovery)
  - **Thesis Memory, Exporters & Draft Audit** (`thesis-memory.json`, BibTeX/RIS/Markdown/PRISMA matrix, anti-hallucination citation audit)
- **`skills/ultraresearch/`** — Deterministic 6-stage Copilot CLI literature-review fleet (`plan → retrieve/snowball/verify → screen/hydrate → parallel specialist lenses → adversarial verification → grounded synthesis + citation audit`).
- **`plugin/skills/`** — The 9 v2 methodological skills (`literature-review`, `citation-snowballing`, `citation-audit`, `claim-verifier`, `evidence-matrix`, `gap-finder`, `paper-deep-read`, `peer-review-simulator`, `thesis-synthesis`).
- **`setup.sh`** — Idempotent installer that creates an isolated local `.venv`, symlinks `ultraresearch` into `~/.copilot/skills/ultraresearch`, and safely merges the `researchpilot` MCP entry into `~/.copilot/mcp-config.json`.
- **`tests/`** — Offline unit & MCP protocol test suites.

## Quick Setup

From the dotfiles root (using `just` or directly):

```bash
# Preview changes without touching any files
./researchpilot/setup.sh --dry-run
# or: just install-researchpilot --dry-run

# Install isolated venv + symlink ultraresearch + merge ~/.copilot/mcp-config.json
./researchpilot/setup.sh
# or: just install-researchpilot

# Verify installation health
./researchpilot/setup.sh --check
# or: just check-researchpilot
```

### Additional `setup.sh` Options

| Flag | Description |
| --- | --- |
| `--dry-run` | Preview planned venv, symlink, and `mcp-config.json` changes without writing anything |
| `--check` | Read-only verification of Python, venv, skill symlink, MCP entry, and optional env vars |
| `--with-methodological-skills` | Also symlink the 9 methodological skills from `plugin/skills/` into `~/.copilot/skills/` |
| `--venv-dir PATH` | Override isolated venv path (default: `researchpilot/.venv` or `$RESEARCHPILOT_VENV`) |
| `--copilot-dir PATH` | Override Copilot directory (default: `~/.copilot` or `$COPILOT_HOME`) |
| `--no-venv` | Skip venv creation and register system `python3` with `PYTHONPATH` |
| `--uninstall` | Remove dotfiles-managed symlinks, `researchpilot` MCP entry (with backup), and `.venv` |

### Safety Guarantees

- **Isolated Python environment**: installs into `researchpilot/.venv` without touching system Python.
- **Non-destructive config merge**: preserves all other `mcpServers` entries in `~/.copilot/mcp-config.json`, creates a timestamped `.bak.<YYYYMMDD-HHMMSS>` backup before any modification, and writes atomically.
- **No secrets in dotfiles**: `mcp-config.json` contains no API keys or personal emails. Export optional variables in your local shell profile (see `.env.example`):

```bash
export RESEARCHPILOT_EMAIL="you@example.com"   # recommended for OpenAlex/CrossRef; required for Unpaywall
# Optional rate-limit / auth tokens:
# export OPENALEX_API_KEY="..."
# export S2_API_KEY="..."
# export OPENREVIEW_TOKEN="..."
```

## Verification & Tests

Run the full offline test suite (ResearchPilot core, MCP stdio server, helper scripts, and `ultraresearch` fleet tests):

```bash
cd researchpilot
python3 -m pytest tests skills/ultraresearch/scripts/test_ultraresearch.py
```

Preview an `ultraresearch` fleet run without spawning agents:

```bash
python3 ~/.copilot/skills/ultraresearch/scripts/ultraresearch.py "dataset generation for tool calling" --dry-run
```

## License

Adapted from [JosephElvisMaman1/ResearchPilot-Skills](https://github.com/JosephElvisMaman1/ResearchPilot-Skills), MIT-licensed (see `LICENSE`).
