#!/usr/bin/env python3
"""copilot_fleet — the shared headless-`copilot -p` fleet engine.

ONE reviewed implementation of the subprocess mechanism that every workflow-based Copilot skill
(ultraplan, ultrareview, skill-creator's run_eval) relies on. It exists because Copilot CLI has no
in-session Workflow engine, so deterministic multi-agent orchestration is reproduced by fanning out
parallel headless `copilot -p` children and keeping the scoring/selection in Python.

This file is VENDORED byte-identically into each skill's scripts/ dir (skills must stay
self-contained / individually distributable). Canonical home: skill-creator/scripts/copilot_fleet.py
— edit THERE, then re-vendor with `cp` into ultraplan/scripts/ and ultrareview/scripts/. Run
`python skill-creator/scripts/check_fleet_sync.py` to confirm the three copies are byte-identical (it
exits nonzero on drift — a one-copy fix that isn't propagated silently reintroduces 3-way divergence).

What it centralizes (the bits that used to be re-implemented — and had drifted — in three places):
  - build_cmd      : the `copilot -p ...` argv, incl. `-s/--silent`, per-stage `--effort`, deny-list
  - scrubbed_env   : drop COPILOT_CLI/INTERACTIVE/SESSION_ID (defensive: a child run shouldn't
                     inherit a parent interactive session's guard vars; empirically harmless when set)
  - run_copilot    : spawn + capture, returning (text, status) so callers can tell an
                     INFRASTRUCTURE failure (timeout/crash/empty) from a model that produced output;
                     own process-group + SIGKILL-on-timeout (no orphaned sessions); optional
                     retry-with-nudge on a caller-supplied validate() (parse-miss recovery)
  - kill_group     : process-group SIGKILL helper (used by run_eval's bespoke streaming reader too)
  - run_pool       : ordered thread-pool fan-out (exceptions -> None)

Stdlib only — importable as a flat module (`import copilot_fleet`) or under a package
(`from scripts import copilot_fleet`). No intra-package imports.
"""

from __future__ import annotations

import concurrent.futures
import os
import signal
import subprocess
import sys

__version__ = "1.1.0"

# Vars a child `copilot -p` should not inherit from a parent INTERACTIVE Copilot session. Scrubbing
# them is defensive consistency (the reference run_eval.py does it); empirically a headless run is
# NOT blocked by their presence on v1.0.66, so this is insurance, not the load-bearing fix — the
# real protection against a "fleet silently failed" false result is the caller checking `status`.
_GUARD_VARS = ("COPILOT_CLI", "COPILOT_INTERACTIVE", "COPILOT_SESSION_ID")

# Valid `--reasoning-effort` levels on Copilot CLI (from `copilot --help`, v1.0.92). `--effort` is an
# undocumented alias, so the documented flag is used.
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_FLAG = "--reasoning-effort"

# status values run_copilot can return:
OK, EMPTY, TIMEOUT, SPAWN_ERROR, NONZERO = "ok", "empty", "timeout", "spawn_error", "nonzero"


def scrubbed_env() -> dict:
    """A copy of the environment with the nested-session guard vars removed."""
    return {k: v for k, v in os.environ.items() if k not in _GUARD_VARS}


def build_cmd(prompt: str, *, deny_tools, add_dir: str, model: str | None = None,
              effort: str | None = None, silent: bool = True, allow_all: bool = True,
              extra_dirs=()) -> list:
    """Assemble the `copilot -p` argv.

    deny_tools : iterable of tool names to deny (deny wins over --allow-all-tools); this is the
                 read-only / plan-only guarantee (e.g. ['apply_patch','bash','shell'] for a fully
                 read-only fleet, or ['apply_patch','task'] to keep bash for git but block edits).
    silent     : pass -s/--silent so `copilot -p` emits only the agent response (no stats banner).
    effort     : one of EFFORT_LEVELS, or None to inherit the session's effort.
    extra_dirs : additional directories to grant access to (e.g. a scratch dir for repro scripts).
    """
    cmd = ["copilot", "-p", prompt]
    if allow_all:
        cmd.append("--allow-all-tools")   # required for non-interactive use
    cmd.append("--no-ask-user")           # fully autonomous
    if silent:
        cmd.append("-s")                  # only the agent response — no banner to scrape
    for t in deny_tools:
        cmd += ["--deny-tool", t]
    cmd += ["--add-dir", add_dir]
    for d in extra_dirs or ():
        cmd += ["--add-dir", d]
    if model:
        cmd += ["--model", model]
    if effort:
        if effort not in EFFORT_LEVELS:
            raise ValueError(f"effort {effort!r} not in {EFFORT_LEVELS}")
        cmd += [EFFORT_FLAG, effort]
    return cmd


def kill_group(proc) -> None:
    """SIGKILL a process's whole group so a killed `copilot -p` leaves no orphaned children."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _run_once(prompt, *, deny_tools, add_dir, timeout, model, effort, silent, label, verbose,
              extra_dirs=()):
    """Spawn one `copilot -p`, capture stdout, return (text, status). No retry. Never raises."""
    try:
        cmd = build_cmd(prompt, deny_tools=deny_tools, add_dir=add_dir, model=model,
                        effort=effort, silent=silent, extra_dirs=extra_dirs)
    except ValueError as e:
        if verbose:
            print(f"[error] {label}: {e}", file=sys.stderr)
        return "", SPAWN_ERROR
    try:
        proc = subprocess.Popen(cmd, cwd=add_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True, env=scrubbed_env())
    except Exception as e:  # noqa: BLE001
        if verbose:
            print(f"[error] {label}: {e}", file=sys.stderr)
        return "", SPAWN_ERROR
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if verbose:
            print(f"[timeout] {label} after {timeout}s (killed process group)", file=sys.stderr)
        return "", TIMEOUT
    if proc.returncode not in (0, None):
        if verbose:
            print(f"[rc={proc.returncode}] {label}: {(err or '').strip()[:200]}", file=sys.stderr)
        return out or "", NONZERO
    text = out or ""
    return text, (OK if text.strip() else EMPTY)


def _safe_validate(validate, text) -> bool:
    """True if the reply is acceptable. A validator that RAISES is treated as a parse-miss (False),
    never propagated — otherwise a bad validator would crash a whole stage (triage/synth run on the
    main thread with no surrounding try/except)."""
    if validate is None:
        return True
    try:
        return bool(validate(text))
    except Exception:  # noqa: BLE001
        return False


def run_copilot(prompt, *, deny_tools, add_dir, timeout, model=None, effort=None, silent=True,
                validate=None, retries=0, nudge=None, label="", verbose=False, extra_dirs=()):
    """Run one headless `copilot -p`, returning (text, status).

    status ∈ {ok, empty, timeout, spawn_error, nonzero}. 'ok' means the model produced non-empty
    output — an EMPTY string is NOT 'no findings' (a healthy 'no findings' reply is still non-empty);
    this lets callers distinguish infrastructure failure from a legitimately-empty result.

    Retry policy: ONLY a PARSE-MISS is retried — the call ran ('ok') but `validate(text)` rejected the
    reply, which a re-prompt with `nudge` can fix. A timeout / nonzero-exit / empty / spawn-error is
    an INFRASTRUCTURE failure a nudge cannot fix (and retrying would burn another full timeout), so it
    is returned immediately. This still improves on the drivers' old drop-on-failure AND the Claude
    originals (which also drop), without the cost/latency of retrying unrecoverable failures.
    """
    default_nudge = ("Your previous reply could not be parsed. Output ONLY the required JSON value "
                     "— no prose, no explanation, no code fence.")
    attempt_prompt = prompt
    text, status = "", SPAWN_ERROR
    for attempt in range(retries + 1):
        text, status = _run_once(attempt_prompt, deny_tools=deny_tools, add_dir=add_dir,
                                 timeout=timeout, model=model, effort=effort, silent=silent,
                                 label=label, verbose=verbose, extra_dirs=extra_dirs)
        if status != OK:
            return text, status          # infra failure — a nudge can't help; don't burn a retry
        if _safe_validate(validate, text):
            return text, status          # validated (or no validator) → done
        if attempt < retries:            # parse-miss with budget left → nudge & re-run
            attempt_prompt = prompt + "\n\n" + (nudge or default_nudge)
            if verbose:
                print(f"[retry {attempt + 1}/{retries}] {label}: parse-miss, re-prompting", file=sys.stderr)
    return text, status


def run_pool(jobs: list, workers: int) -> list:
    """Run zero-arg callables concurrently; return results IN ORDER (an exception -> None)."""
    results = [None] * len(jobs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(j): i for i, j in enumerate(jobs)}
        for fut in concurrent.futures.as_completed(futs):
            i = futs[fut]
            try:
                results[i] = fut.result()
            except Exception:  # noqa: BLE001
                results[i] = None
    return results
