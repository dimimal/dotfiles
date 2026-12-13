# ultrareview (Copilot CLI Skill)

Deterministic multi-agent **code review** and **debugging** fleet for GitHub Copilot CLI.

## Origin & Attribution

`ultrareview` is a **Copilot CLI port** of Claude Code's deterministic `ultrareview` Workflow
(originally `~/.claude/workflows/ultrareview.js`), implemented as a stdlib-only Python driver
(`scripts/ultrareview.py` + `scripts/copilot_fleet.py`) that spawns parallel headless `copilot -p`
reviewers and enforces keep/drop confidence gating in code.

Extended in **v2 (`2.0.0-copilot`)** with:
- **Debug goal** (`--symptom`, `--symptom-file`, `--test-cmd`) with `rootcause` / `regression` / `repro` lenses and scratch-dir reproductions
- **Inline sharded diffs** (including untracked files) and path-gated lenses (`tests`, `quant`) plus custom `.ultrareview/lenses.json`
- **Deterministic pre-verify checks** (path existence, hunk tagging, cross-lens dedup) and **mechanical verbatim-evidence verification** + borderline tiebreak votes
- **CI outputs**: `--fail-on <severity>`, `--sarif-out` (SARIF 2.1.0), `--json-out`, and explicit exit `2` on inconclusive runs

See `references/design.md` for the full fidelity map and `SKILL.md` for usage.

## What's Included

- **`SKILL.md`** — Copilot CLI skill definition and prompt instructions.
- **`scripts/ultrareview.py`** — Zero-dependency Python 3 driver orchestrating `Triage → Parallel Lenses → Dedup → Adversarial Verify → Synthesize`.
- **`scripts/copilot_fleet.py`** — Shared stdlib subprocess engine for headless `copilot -p` runs (process-group timeout cleanup, parse-miss retry, tool deny-list).
- **`references/design.md`** — Architecture & fidelity notes vs. Claude Code's `ultrareview.js`.
- **`references/pr-resolution.md`** — Guide for resolving authoritative PR merge-base, head SHA, and changed-file list on GitHub and Azure DevOps.
- **`setup.sh`** — Idempotent installer symlinking `ultrareview/` into `~/.copilot/skills/ultrareview`.

## Quick Setup

From the dotfiles root (via `just` or directly):

```bash
# Preview changes without modifying any files
./ultrareview/setup.sh --dry-run
# or: just install-ultrareview --dry-run

# Symlink into ~/.copilot/skills/ultrareview
./ultrareview/setup.sh
# or: just install-ultrareview

# Verify installation health
./ultrareview/setup.sh --check
# or: just check-ultrareview
```

### `setup.sh` Options

| Flag | Description |
| --- | --- |
| `--dry-run` | Preview planned symlink changes without writing anything |
| `--check` | Verify `python3`, `copilot` CLI, skill symlink, and driver syntax |
| `--copilot-dir PATH` | Override Copilot directory (default: `~/.copilot` or `$COPILOT_HOME`) |
| `--uninstall` | Remove the dotfiles-managed `~/.copilot/skills/ultrareview` symlink |

## Quick Usage

Preview lenses, diff shards, and call count without spawning any agents:

```bash
python3 ~/.copilot/skills/ultrareview/scripts/ultrareview.py \
  --repo /abs/path/to/repo --mode working --dry-run
```

Run a full branch review with JSON + SARIF output:

```bash
python3 ~/.copilot/skills/ultrareview/scripts/ultrareview.py \
  --repo /abs/path/to/repo --mode branch --base main --head HEAD \
  --json-out review.json --sarif-out review.sarif --verbose
```
