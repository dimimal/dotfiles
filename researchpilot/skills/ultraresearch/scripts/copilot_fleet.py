#!/usr/bin/env python3
"""copilot_fleet — headless `copilot -p` fleet engine for ultraresearch.

Spawns isolated headless `copilot -p` children with explicit model, reasoning-effort,
tool deny-list, MCP disable flags (for fast startup), process-group timeout SIGKILL,
and parse-miss retry-with-nudge. Stdlib only.
"""

from __future__ import annotations

import concurrent.futures
import os
import signal
import subprocess
import sys

__version__ = "1.2.0-research"

_GUARD_VARS = ("COPILOT_CLI", "COPILOT_INTERACTIVE", "COPILOT_SESSION_ID")

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_FLAG = "--reasoning-effort"

OK, EMPTY, TIMEOUT, SPAWN_ERROR, NONZERO = "ok", "empty", "timeout", "spawn_error", "nonzero"


def scrubbed_env() -> dict[str, str]:
    """Return a copy of os.environ with nested-session guard vars removed."""
    return {k: v for k, v in os.environ.items() if k not in _GUARD_VARS}


def build_cmd(
    prompt: str,
    *,
    deny_tools: list[str] | tuple[str, ...],
    add_dir: str,
    model: str | None = None,
    effort: str | None = None,
    silent: bool = True,
    allow_all: bool = True,
    extra_dirs: tuple[str, ...] | list[str] = (),
    disable_builtin_mcps: bool = True,
    disable_mcp_servers: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """Assemble the headless `copilot -p` argv."""
    cmd = ["copilot", "-p", prompt]
    if allow_all:
        cmd.append("--allow-all-tools")
    cmd.append("--no-ask-user")
    if silent:
        cmd.append("-s")
    if disable_builtin_mcps:
        cmd.append("--disable-builtin-mcps")
    for server in disable_mcp_servers or ():
        cmd += ["--disable-mcp-server", server]
    for tool in deny_tools:
        cmd += ["--deny-tool", tool]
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


def kill_group(proc: subprocess.Popen[str]) -> None:
    """SIGKILL a process's whole process group so timed-out runs leave no orphans."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_once(
    prompt: str,
    *,
    deny_tools: list[str] | tuple[str, ...],
    add_dir: str,
    timeout: int,
    model: str | None,
    effort: str | None,
    silent: bool,
    label: str,
    verbose: bool,
    extra_dirs: tuple[str, ...] | list[str] = (),
    disable_builtin_mcps: bool = True,
    disable_mcp_servers: tuple[str, ...] | list[str] = (),
) -> tuple[str, str]:
    try:
        cmd = build_cmd(
            prompt,
            deny_tools=deny_tools,
            add_dir=add_dir,
            model=model,
            effort=effort,
            silent=silent,
            extra_dirs=extra_dirs,
            disable_builtin_mcps=disable_builtin_mcps,
            disable_mcp_servers=disable_mcp_servers,
        )
    except ValueError as exc:
        if verbose:
            print(f"[error] {label}: {exc}", file=sys.stderr)
        return "", SPAWN_ERROR

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=add_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env=scrubbed_env(),
        )
    except Exception as exc:
        if verbose:
            print(f"[error] {label}: {exc}", file=sys.stderr)
        return "", SPAWN_ERROR

    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        if verbose:
            print(f"[timeout] {label} after {timeout}s (killed process group)", file=sys.stderr)
        return "", TIMEOUT

    if proc.returncode not in (0, None):
        if verbose:
            print(f"[rc={proc.returncode}] {label}: {(err or '').strip()[:240]}", file=sys.stderr)
        return out or "", NONZERO

    text = out or ""
    return text, (OK if text.strip() else EMPTY)


def _safe_validate(validate, text: str) -> bool:
    if validate is None:
        return True
    try:
        return bool(validate(text))
    except Exception:
        return False


def run_copilot(
    prompt: str,
    *,
    deny_tools: list[str] | tuple[str, ...],
    add_dir: str,
    timeout: int,
    model: str | None = None,
    effort: str | None = None,
    silent: bool = True,
    validate=None,
    retries: int = 1,
    nudge: str | None = None,
    label: str = "",
    verbose: bool = False,
    extra_dirs: tuple[str, ...] | list[str] = (),
    disable_builtin_mcps: bool = True,
    disable_mcp_servers: tuple[str, ...] | list[str] = (),
) -> tuple[str, str]:
    """Run one headless `copilot -p`, returning (text, status).

    Retries only parse-misses (status == OK but validate(text) is False).
    """
    default_nudge = (
        "Your previous reply could not be parsed. Output ONLY the required JSON value "
        "— no prose, no explanation, no markdown code fence."
    )
    attempt_prompt = prompt
    text, status = "", SPAWN_ERROR
    for attempt in range(retries + 1):
        text, status = _run_once(
            attempt_prompt,
            deny_tools=deny_tools,
            add_dir=add_dir,
            timeout=timeout,
            model=model,
            effort=effort,
            silent=silent,
            label=label,
            verbose=verbose,
            extra_dirs=extra_dirs,
            disable_builtin_mcps=disable_builtin_mcps,
            disable_mcp_servers=disable_mcp_servers,
        )
        if status != OK:
            return text, status
        if _safe_validate(validate, text):
            return text, status
        if attempt < retries:
            attempt_prompt = prompt + "\n\n" + (nudge or default_nudge)
            if verbose:
                print(
                    f"[retry {attempt + 1}/{retries}] {label}: parse-miss, re-prompting",
                    file=sys.stderr,
                )
    return text, status


def run_pool(jobs: list, workers: int) -> list:
    """Run zero-arg callables concurrently; return results in submission order."""
    results = [None] * len(jobs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(j): i for i, j in enumerate(jobs)}
        for fut in concurrent.futures.as_completed(futs):
            idx = futs[fut]
            try:
                results[idx] = fut.result()
            except Exception:
                results[idx] = None
    return results
