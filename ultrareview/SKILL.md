---
name: ultrareview
description: >-
  Thorough multi-agent CODE REVIEW or DEBUGGING over a set of changes: a deterministic fleet triages,
  reviews through parallel lenses (correctness, cross-file contracts, conventions, security,
  maintainability, git-history regressions, test correctness, quantization/ONNX numerics),
  verifies every finding with a mechanical evidence check, and synthesizes one verdict with fixes.
  Debug mode (symptom, traceback, or failing test) traces root causes, finds the introducing
  commit, and builds reproductions. Trigger on "ultrareview", "ultrareview debug", "review this
  PR/branch/diff with a fleet", "deep/thorough/multi-agent code review", or a high-signal review of
  a branch, working tree, or Azure DevOps PR before merging. Never edits the repo. For quick cleanup
  use simplify; to plan use ultraplan; to drive a PR to merge use pr-to-completion.
metadata:
  version: 2.0.0-copilot
  source: Copilot CLI port of Claude Code's ultrareview Workflow (driver-script form), extended in v2 with debugging, sharding, dedup, evidence checks, tiebreak votes and CI outputs
---

# ultrareview — deterministic multi-agent review & debugging fleet

Fans out a fleet of independent reviewers, then **adversarially verifies every finding** so that
only high-confidence, evidence-backed issues remain. Without that, a single-pass review buries the
real bugs under nitpicks. It **reviews and debugs; it does not edit**. Every child runs with
`apply_patch` and `task` denied. Throwaway repro scripts may only go in a scratch dir outside the
repo, which is deleted afterwards.

The orchestration lives in `scripts/ultrareview.py`. It runs headless `copilot -p` children through
`scripts/copilot_fleet.py`, and it makes every keep/drop decision in Python. See
`references/design.md` for the design.

## Two goals

| | **review** (default) | **debug** (`--symptom`, `--symptom-file`, or a failing `--test-cmd`) |
|---|---|---|
| Lenses | bugs, contracts, conventions, security, simplify, history, + tests (if test files changed), + quant (if quant/ONNX paths changed) | rootcause, regression, repro, bugs, contracts, + quant (if relevant) |
| Verify asks | "is this real and introduced by the change?" | "is this real AND does it cause the symptom?" |
| Output | ordered findings with evidence + fix, verdict (approve / approve with fixes / request changes), next steps | ranked root causes, unconfirmed hypotheses (score 40–79), next experiments/fixes |

`--goal auto` (default) switches to debug when a symptom is given or the test command fails.

## Pipeline

1. **Scope.** Reads `base...head` (or the working tree **including untracked files**) and computes the
   changed hunks. Refs are checked up front, so a bad `--base`/`--head` fails immediately.
2. **Triage** (review only). One cheap call (`--reasoning-effort low`) that can skip trivial changes.
3. **Review.** Lenses run in parallel, one call per lens per diff shard. **The diff is inlined in each
   prompt**, so every lens sees the same input. Large diffs are split into shards of at most
   `--inline-diff-limit` characters.
4. **Deterministic checks.** Findings that cite nonexistent files are dropped. Each finding is tagged
   inside or outside the changed hunks. Duplicates raised by several lenses are merged (same file,
   nearby lines, similar title), and the merged finding records every lens that raised it.
5. **Verify.** One adversarial verifier per unique finding, highest severity first, capped by
   `--max-verify`. The verifier tries to *refute* the finding, may reproduce it in the scratch dir,
   can re-rate severity, and must quote code **verbatim**.
   - Python keeps a finding only if the mean score is ≥ 80, a majority of votes say keep, **and** the
     quoted evidence really exists in the file or diff.
   - Blocker/high findings that score 65–89 on the first vote get a **second, independent vote**.
6. **Synthesize.** Writes the verdict and next steps, and may mark duplicates and an order *by id*.
   It **cannot add or rewrite findings**.

## Scope the diff correctly FIRST

For an Azure DevOps PR, resolve the real `base`/`head`/file list **from the PR** and run inside a
worktree at the PR head (`references/pr-resolution.md`). A stale local `main` silently turns
`base...head` into a superset of the PR. Pass the PR's file list with `--changed-files-file`; the
driver warns on any mismatch. Confirm there's no warning (or that `diff-scope check OK` appears)
before trusting findings.

## How to run it

Launch the driver as an **async** bash shell. It runs for several minutes, and you're notified when
it exits; read the output with `read_bash`. The final review is printed to stdout as Markdown.

```bash
S=~/.copilot/skills/ultrareview/scripts
# review a branch / PR (resolved refs)
python $S/ultrareview.py --repo /abs/repo --mode branch --base <mergeBaseSHA> --head <tipSHA> \
  --changed-files-file ado_files.txt --json-out review.json --verbose
# review uncommitted work (incl. untracked files)
python $S/ultrareview.py --repo /abs/repo --mode working --verbose
# debug: a failing test drives the investigation
python $S/ultrareview.py --repo /abs/repo --mode branch --base main --head HEAD \
  --test-cmd "pytest tests/test_export.py -x -q" --verbose
# debug: a pasted traceback / bug report
python $S/ultrareview.py --repo /abs/repo --mode working --symptom-file /tmp/traceback.txt --verbose
```

Always `--dry-run` first on big changes. It prints the lenses, the shards and the planned call count,
and spawns nothing.

## Knobs

- `--lenses a,b` runs exactly those lenses; `--skip-lenses x` skips some. `--lens-file f.json`
  (repeatable) adds custom lenses, and `<repo>/.ultrareview/lenses.json` is loaded automatically. The
  format is `[{"key","prompt","goals":["review"|"debug"],"applies_to":"<path regex>"}]`.
- `--inline-diff-limit N` (default 60000 chars per shard; 0 = agents read the diff with git) and
  `--max-shards N` (default 6; anything beyond that goes into one git-read shard).
- `--max-verify N` (default 40 unique findings). The overflow is lowest severity and is **reported**.
- `--no-tiebreak`, `--no-evidence-check`, `--no-triage`.
- `--workers N` (default 6) and `--timeout S` (default 600). Lower `--workers` if you hit plan
  concurrency or quota limits.
- `--fail-on high` makes the driver exit 1 when a confirmed finding is at or above that severity (CI
  gate). `--sarif-out f.sarif` writes results for ADO/GitHub code scanning.
- Per-stage tiers: set `ULTRAREVIEW_MODEL_{TRIAGE,REVIEW,VERIFY,SYNTH}` and
  `ULTRAREVIEW_EFFORT_{...}` (`none|minimal|low|medium|high|xhigh|max|inherit`). Triage defaults to
  `low`; the other stages inherit the session. Invalid values fail fast with exit 2.

## Reading the result

- **`REVIEW INCONCLUSIVE` (exit 2):** the fleet didn't actually run (every review or every verifier
  failed). This is NOT an approval; re-run it.
- **Coverage warnings** (failed calls, unverified overflow) mean partial coverage; the verdict says so.
- Each finding shows `file:line`, the lenses that raised it, the score (and both votes if there was a
  tiebreak), whether it's outside the diff, any severity re-rating, the verbatim evidence, the fix,
  and the repro if one was run.
- In debug mode, also read **Unconfirmed hypotheses**. The true cause is often there when it couldn't
  be proven, and they come with next steps.
- Check findings in-tree before posting to a PR (use the `code-review` skill's ADO thread recipes or
  `pr-to-completion`). A finding on a file outside the PR means the scope was wrong.

## Don't

- Don't run it against a PR without resolved refs and a matching file list.
- Don't block the session on it; run it async.
- Don't re-enable `apply_patch` or `task` for the fleet. The no-edit guarantee is deliberate.
- Don't treat a confirmed finding as ground truth; verify it before acting.
