# ultrareview port — fidelity map (Claude Code Workflow → Copilot driver)

Source of truth: Claude Code's `~/.claude/workflows/ultrareview.js` (a deterministic `Workflow`
program). Copilot CLI has **no in-session Workflow engine**, so this skill reproduces ultrareview as a
bundled driver (`scripts/ultrareview.py`) that orchestrates the same fleet via parallel **headless
`copilot -p`** sessions and does the confidence gating + synthesis selection in Python. This file
records what is preserved exactly and what is approximated, so the port is honest.

## Preserved 1:1 (the substance)

| Element | ultrareview.js | this driver |
|---|---|---|
| **Phase structure** | Triage → Review → Verify → Synthesize | identical, same order |
| **Triage gate** | skip if `reviewable=false` (trivial/empty/auto-gen/formatting/version-bump) | identical wording + early-return |
| **6 review lenses** | bugs, conventions, quant, security, simplify, history | identical foci + prompts (verbatim) |
| **quant lens** | the domain lens: observer/scale/zp, granularity+axis, dtype/packing, QDQ placement, calib, LSQ/STE, registry wiring | carried verbatim |
| **Confidence rubric** | the /code-review 0–100 rubric + false-positive list | carried verbatim (CLAUDE.md → "repo instruction files") |
| **Keep gate** | `keep = v.keep && v.score >= 80` | **identical — Python `parse_verdict`** (keep iff model-keep AND score≥80) |
| **Verify independence** | each finding re-inspected by a separate agent | identical: one headless `copilot -p` per finding |
| **Synthesis** | tech-lead dedup by file:line, severity order, one verdict, invent nothing | identical prompt; severity order also enforced in code |
| **Stats** | `{files, raw, confirmed}` | identical |
| **Graceful degradation** | `.filter(Boolean)` on failed agents | failed/timeout/parse-fail calls → dropped finding / score 0 |
| **Pipeline streaming** | `pipeline()` verifies a lens's findings as soon as that lens lands (no barrier) | identical: verifies fan out per-lens via a shared thread pool as each review completes |

The deterministic core — the fixed lens matrix, the ≥80 keep gate computed in code, the
dedup/severity-ordered synthesis — is reproduced exactly in Python. Whether a finding survives is a
code decision, not model discretion.

## Approximated (Copilot limitations — playbook gap #1)

| Element | ultrareview.js | this driver | residual loss |
|---|---|---|---|
| **Per-agent model/effort tiers** | `model:'haiku'` triage/verify, `'sonnet'` review/synth | **effort tier ON for triage only** (`--effort low`); review/**verify**/synth inherit session effort (verify is the precision gate — deliberately not lowered); optional `--model`/`--effort` per stage via `ULTRAREVIEW_MODEL_*` / `ULTRAREVIEW_EFFORT_*` | a NEW cost default (effort≠model; only the cheapest stage is tiered). Per-model pinning stays off — model ids aren't enumerable here |
| **Schema-validated outputs** | enforced JSON Schema per `agent()` (TRIAGE/FINDINGS/VERDICT/SYNTH) | strict JSON **requested** in every prompt + tolerant parsing (`extract_json`); a structured-stage parse-miss is **retried once with a nudge** before drop; still-malformed → dropped finding / score 0 / proceed | a reply that won't parse after one retry is dropped; a malformed triage **proceeds with review** (safer than skipping) |
| **Read-only fleet** | review agents are `agentType:'Explore'` — read-only but **keep Bash** | `--deny-tool apply_patch --deny-tool task` on every call; **bash STAYS allowed** | same no-edit property as the original (Explore couldn't edit files); bash is required so reviewers can run `git diff`/`log`/`blame`. NOT a fully sandboxed read-only fleet like the ultraplan driver (which denies bash because planning needs no git) |
| **Engine determinism** | the harness guarantees the fan-out | the Python driver guarantees it (fixed loop, not model discretion) | none in the driver; the only nondeterminism is each headless agent's own output (same as the original) |

## Hardening beyond the original (Copilot-side robustness the JS Workflow got from its engine)

The Claude Workflow engine handled infra failure, budget, and progress for free; on Copilot the driver
must, so it adds three guards the JS didn't need:

- **REVIEW INCONCLUSIVE gate** — because `copilot -p` failure (timeout / quota / crash) returns an
  empty string indistinguishable from "no findings", the engine returns a `status` and the driver
  refuses to print a clean bill of health when **0 lenses produced output or every verifier failed**;
  it emits `REVIEW INCONCLUSIVE` and exits 2 instead of a false LGTM.
- **`--max-verify` cost cap (severity-aware)** — the per-finding verify stage is the widest fan-out, so
  a noisy diff could spawn dozens of premium sessions (and, pre-gate, exhaust quota into a false
  clean). The driver streams verifiers up to a soft cap, then fills the remaining budget
  **highest-severity-first** (so blocker/high are verified before any lower-severity finding) up to a
  3× hard ceiling; only the lowest-severity overflow is dropped, and the count is **reported** on every
  surface (stats line, `verify_truncated`, and the all-clear verdict caveat — never a silent cap).
- **Parse-miss retry** — a structured stage that returns unparseable output is re-prompted once with a
  nudge before being dropped (better than both the prior drivers and the JS, which drop outright).

## Why bash must stay allowed (the one safety-surface difference vs ultraplan)

Every lens reads the change with `git -C <repo> diff <base>...<head>`, and the `history` lens runs
`git log` / `git blame`. There is no read-only "git tool" — git is invoked through `bash`. So, unlike
the `ultraplan` driver (which denies `bash`/`shell` for a fully sandboxed plan-only fleet), this
driver **must** keep `bash`. The read-only guarantee is therefore "no file edits" (`apply_patch`
denied) + "no nested fan-out" (`task` denied) + read-only intent in every prompt — matching the
original's `Explore` reviewers, which kept Bash but could not edit. The fleet runs against the user's
own repo (or a throwaway worktree at the PR head), reads it, and writes nothing.

## Diff-scope correctness (a first-class fidelity element, not an add-on)

The original's args (`{repo, base, head, mode, changedFiles, claudeMdPaths}`) exist precisely so the
fleet reviews the **right** diff. Passing a PR URL / JSON string instead of structured refs silently
reviews `main...HEAD` of a possibly-stale local checkout — the documented failure that wasted ~1M
tokens twice (see `references/pr-resolution.md`, distilled from the `ultrareview-pr-args-gotcha`
memory). This driver carries that forward and hardens it: it **auto-derives** the changed-file list
from `base...head` (so the displayed scope always matches what the agents diff) and, given the PR's
authoritative list via `--changed-files-file`, **warns loudly on any mismatch** — the exact
cross-check the gotcha demands, now enforced in code rather than left to the operator.

## Execution model difference

ultrareview.js runs **in-session** as a Workflow. This driver runs as a **subprocess fleet**: the
agent launches `python scripts/ultrareview.py`, which spawns short-lived `copilot -p` children
(1 triage + 6 review + one verifier per finding + 1 synth), waits on them, and prints the final review
to stdout. It is bounded and terminating (not a looping watcher). A per-call timeout kills the child's
whole process group, so a stuck call cannot orphan a session. Same `copilot -p` mechanism shipped in
`skill-creator`'s `run_eval.py` and the `ultraplan` driver.

## Headless invocation (per call)

All stages go through the shared `scripts/copilot_fleet.py` engine (vendored byte-identically across
the workflow skills; `check_fleet_sync.py` guards against drift). Per call:

```
copilot -p "<prompt>" --allow-all-tools --no-ask-user -s \
  --deny-tool apply_patch --deny-tool task --add-dir <ABS repo> \
  [--model <id>] [--effort <none|low|medium|high|xhigh|max>]
```
`--allow-all-tools` is required for non-interactive use; `--deny-tool apply_patch` and `--deny-tool
task` enforce a no-edit / no-nested-fan-out fleet (deny wins; confirmed live the edit tool is
`apply_patch`) while leaving `bash` for read-only git. `-s/--silent` emits only the agent response
(verified clean — no banner). `--effort` cost-tiers only the cheap **triage** stage to `low`;
**verify stays at session effort** — it is the sole 0-100 gate to `confirmed`, so it is deliberately
not degraded. The repo path is absolute so `--add-dir` and `cwd=repo` agree. The engine returns
`(text, status)`, so an infra failure is distinguishable from a legitimately-empty reply (the basis of
the **REVIEW INCONCLUSIVE** gate), and **retries a structured-stage parse-miss once** before dropping.

## v2 (2.0.0) — review quality & debugging

v2 keeps every element above and changes the following. The full rationale is in the pack's
`docs/V2-CHANGES.md`.

- **Inputs.** The driver computes and inlines the diff, sharded and size-guarded to stay under the
  128 KiB argv limit. Untracked files are included. Lenses are path-gated (`tests`, `quant`).
  `contracts` is new, and custom lenses can be added.
- **Gate.** `confirmed` requires all of: the vote mean is ≥ 80, a majority of votes say keep, and a
  mechanical evidence check passes (a quoted code line must exist in the file at head or in its
  diff). Borderline blocker/high findings (65–89) get a second, independent vote. Before
  verification, findings are path-checked, deduplicated across lenses, and ordered by severity.
- **Synth** is limited to verdict, duplicate ids, order, and next steps; it cannot add or rewrite
  findings.
- **Debug goal** (`--symptom`, `--symptom-file`, `--test-cmd`): `rootcause`/`regression`/`repro`
  lenses, a symptom-aware verifier, and unconfirmed hypotheses in the output. Repros run only in a
  temporary scratch dir, which is passed as an extra `--add-dir`.
- **Headless flags.** `--effort` is replaced by the documented `--reasoning-effort`, `minimal` is
  accepted, and every `ULTRAREVIEW_*` env value is validated before any spawn.
- **CI.** `--fail-on` (exit 1), `--sarif-out`, and exit 2 for inconclusive runs or bad input.
