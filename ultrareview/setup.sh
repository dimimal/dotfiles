#!/usr/bin/env bash
# Idempotent installer for the ultrareview Copilot CLI skill.
# Symlinks ultrareview/ into ~/.copilot/skills/ultrareview without external deps.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COPILOT_DIR="${COPILOT_HOME:-$HOME/.copilot}"
DRY_RUN=0
CHECK_ONLY=0
UNINSTALL=0

usage() {
    cat <<'EOF'
Usage: ./ultrareview/setup.sh [OPTIONS]

Install or manage the ultrareview Copilot CLI skill (symlink into ~/.copilot/skills/ultrareview).

Options:
  --dry-run             Preview planned symlink changes without modifying any files
  --check               Verify Python, copilot CLI, and ultrareview skill installation health
  --uninstall           Remove the dotfiles-managed ~/.copilot/skills/ultrareview symlink
  --copilot-dir PATH    Override Copilot config directory (default: ~/.copilot or $COPILOT_HOME)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)     DRY_RUN=1; shift ;;
        --check)       CHECK_ONLY=1; shift ;;
        --uninstall)   UNINSTALL=1; shift ;;
        --copilot-dir)
            [[ $# -ge 2 ]] || { echo "[!] --copilot-dir requires a path" >&2; exit 2; }
            COPILOT_DIR="$2"; shift 2 ;;
        -h|--help)     usage; exit 0 ;;
        *)             echo "[!] Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

SKILLS_DIR="$COPILOT_DIR/skills"
TARGET_LINK="$SKILLS_DIR/ultrareview"

ok()   { printf "[✓] %s\n" "$1"; }
warn() { printf "[!] %s\n" "$1"; }
info() { printf "[→] %s\n" "$1"; }

if [[ $CHECK_ONLY -eq 1 ]]; then
    FAIL=0
    if command -v python3 >/dev/null 2>&1; then
        ok "python3 found ($(python3 --version 2>&1))"
    else
        warn "python3 NOT found"; FAIL=1
    fi

    if command -v copilot >/dev/null 2>&1; then
        ok "copilot CLI found ($(command -v copilot))"
    else
        warn "copilot CLI NOT found on PATH (required at runtime)"
    fi

    if [[ -L "$TARGET_LINK" ]]; then
        RESOLVED="$(readlink -f "$TARGET_LINK" 2>/dev/null || readlink "$TARGET_LINK")"
        if [[ "$RESOLVED" == "$SCRIPT_DIR" ]]; then
            ok "Skill symlink OK: $TARGET_LINK -> $RESOLVED"
        else
            warn "Skill symlink points elsewhere: $TARGET_LINK -> $RESOLVED (expected $SCRIPT_DIR)"
            FAIL=1
        fi
    elif [[ -e "$TARGET_LINK" ]]; then
        warn "Non-symlink exists at $TARGET_LINK (run setup.sh to back up and replace)"
        FAIL=1
    else
        warn "Skill not installed at $TARGET_LINK"
        FAIL=1
    fi

    if python3 -B -c 'import pathlib, sys; [compile(pathlib.Path(p).read_text(encoding="utf-8"), p, "exec") for p in sys.argv[1:]]' \
        "$SCRIPT_DIR/scripts/ultrareview.py" "$SCRIPT_DIR/scripts/copilot_fleet.py" 2>/dev/null; then
        ok "Driver scripts syntax OK (ultrareview.py, copilot_fleet.py)"
    else
        warn "Driver scripts failed syntax check"; FAIL=1
    fi

    exit "$FAIL"
fi

if [[ $UNINSTALL -eq 1 ]]; then
    if [[ -L "$TARGET_LINK" ]]; then
        RESOLVED="$(readlink -f "$TARGET_LINK" 2>/dev/null || readlink "$TARGET_LINK")"
        if [[ "$RESOLVED" == "$SCRIPT_DIR" ]]; then
            if [[ $DRY_RUN -eq 1 ]]; then
                info "[dry-run] Would remove symlink $TARGET_LINK"
            else
                rm "$TARGET_LINK"
                ok "Removed symlink $TARGET_LINK"
            fi
        else
            warn "Skipping $TARGET_LINK: points to $RESOLVED (not managed by this dotfiles repo)"
        fi
    elif [[ -e "$TARGET_LINK" ]]; then
        warn "Skipping $TARGET_LINK: not a symlink"
    else
        info "Nothing to uninstall ($TARGET_LINK does not exist)"
    fi
    exit 0
fi

# Install / update symlink
if [[ $DRY_RUN -eq 1 ]]; then
    info "[dry-run] Would ensure directory $SKILLS_DIR"
    if [[ -L "$TARGET_LINK" ]]; then
        info "[dry-run] Would point symlink $TARGET_LINK -> $SCRIPT_DIR"
    elif [[ -e "$TARGET_LINK" ]]; then
        info "[dry-run] Would back up existing $TARGET_LINK and symlink -> $SCRIPT_DIR"
    else
        info "[dry-run] Would create symlink $TARGET_LINK -> $SCRIPT_DIR"
    fi
    exit 0
fi

mkdir -p "$SKILLS_DIR"

if [[ -L "$TARGET_LINK" ]]; then
    RESOLVED="$(readlink -f "$TARGET_LINK" 2>/dev/null || readlink "$TARGET_LINK")"
    if [[ "$RESOLVED" == "$SCRIPT_DIR" ]]; then
        ok "Already installed: $TARGET_LINK -> $SCRIPT_DIR"
        exit 0
    fi
    rm "$TARGET_LINK"
elif [[ -e "$TARGET_LINK" ]]; then
    BACKUP="${TARGET_LINK}.bak.$(date +%Y%m%d-%H%M%S)"
    mv "$TARGET_LINK" "$BACKUP"
    info "Backed up existing $TARGET_LINK to $BACKUP"
fi

ln -s "$SCRIPT_DIR" "$TARGET_LINK"
ok "Installed ultrareview skill: $TARGET_LINK -> $SCRIPT_DIR"
