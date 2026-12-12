#!/usr/bin/env bash
# setup.sh — Idempotent installer for ResearchPilot (package + MCP server + Copilot skills)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RP_DIR="$SCRIPT_DIR"

# Defaults (overridable via CLI flags or environment variables)
COPILOT_DIR="${COPILOT_HOME:-$HOME/.copilot}"
VENV_DIR="${RESEARCHPILOT_VENV:-$RP_DIR/.venv}"
DRY_RUN=false
CHECK_ONLY=false
UNINSTALL=false
USE_VENV=true
WITH_METHODOLOGICAL_SKILLS=false

# Colors (disabled when stdout is not a TTY)
if [ -t 1 ]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    BLUE='\033[0;34m'
    NC='\033[0m'
else
    RED=''; GREEN=''; YELLOW=''; BLUE=''; NC=''
fi

info()    { echo -e "${BLUE}[INFO]${NC}    $*"; }
success() { echo -e "${GREEN}[✓]${NC}      $*"; }
warning() { echo -e "${YELLOW}[WARNING]${NC} $*"; }
error()   { echo -e "${RED}[ERROR]${NC}   $*" >&2; }

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Install or verify ResearchPilot (isolated Python venv, Copilot CLI 'ultraresearch'
skill symlink, and ~/.copilot/mcp-config.json registration).

Options:
  --dry-run                     Preview all actions without modifying any files
  --check                       Verify installation health (read-only; exits 0 if healthy)
  --uninstall                   Remove skill symlink(s) and researchpilot MCP entry (with backup)
  --venv-dir PATH               Path for isolated venv (default: <dotfiles>/researchpilot/.venv)
  --copilot-dir PATH            Copilot config directory (default: ~/.copilot)
  --with-methodological-skills  Also symlink the 9 skills from plugin/skills/
  --no-venv                     Skip venv creation and register system python3 + PYTHONPATH
  -h, --help                    Show this help message

Environment variables (optional, never written into dotfiles or mcp-config.json):
  RESEARCHPILOT_EMAIL           Polite-pool email for OpenAlex/CrossRef (required for Unpaywall)
  OPENALEX_API_KEY              Optional OpenAlex API key
  S2_API_KEY                    Optional Semantic Scholar API key
  OPENREVIEW_TOKEN              Optional OpenReview Bearer token
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --check)
            CHECK_ONLY=true
            shift
            ;;
        --uninstall)
            UNINSTALL=true
            shift
            ;;
        --venv-dir)
            [[ $# -ge 2 ]] || { error "--venv-dir requires a path"; exit 2; }
            VENV_DIR="$2"
            shift 2
            ;;
        --copilot-dir)
            [[ $# -ge 2 ]] || { error "--copilot-dir requires a path"; exit 2; }
            COPILOT_DIR="$2"
            shift 2
            ;;
        --with-methodological-skills)
            WITH_METHODOLOGICAL_SKILLS=true
            shift
            ;;
        --no-venv)
            USE_VENV=false
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            error "Unknown option: $1"
            usage >&2
            exit 2
            ;;
    esac
done

if $CHECK_ONLY && $UNINSTALL; then
    error "--check and --uninstall cannot be used together"
    exit 2
fi

SKILLS_DIR="$COPILOT_DIR/skills"
MCP_CONFIG="$COPILOT_DIR/mcp-config.json"
ULTRARESEARCH_SRC="$RP_DIR/skills/ultraresearch"
ULTRARESEARCH_DST="$SKILLS_DIR/ultraresearch"

# Resolve target Python interpreter path
if $USE_VENV; then
    VENV_PY="$VENV_DIR/bin/python"
    MCP_PYTHON="$VENV_PY"
else
    VENV_PY=""
    MCP_PYTHON="$(command -v python3 || echo python3)"
fi

check_python_version() {
    if ! command -v python3 >/dev/null 2>&1; then
        error "python3 not found on PATH (Python >= 3.9 required)"
        return 1
    fi
    if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)'; then
        error "Python >= 3.9 required (found: $(python3 --version 2>&1))"
        return 1
    fi
    return 0
}

install_venv() {
    if ! $USE_VENV; then
        info "Skipping venv setup (--no-venv); will use $MCP_PYTHON with PYTHONPATH=$RP_DIR"
        return 0
    fi

    if $DRY_RUN; then
        if [ -x "$VENV_PY" ]; then
            info "[dry-run] Reuse existing venv at $VENV_DIR"
        elif command -v uv >/dev/null 2>&1; then
            info "[dry-run] Would create venv via: uv venv --seed \"$VENV_DIR\""
        else
            info "[dry-run] Would create venv via: python3 -m venv \"$VENV_DIR\""
        fi
        info "[dry-run] Would install researchpilot (editable, --no-deps) into $VENV_DIR"
        return 0
    fi

    if [ ! -x "$VENV_PY" ]; then
        info "Creating isolated Python venv at $VENV_DIR..."
        mkdir -p "$(dirname "$VENV_DIR")"
        if command -v uv >/dev/null 2>&1; then
            uv venv --quiet --seed "$VENV_DIR"
        else
            python3 -m venv "$VENV_DIR"
        fi
        success "Created venv at $VENV_DIR"
    else
        info "Reusing existing venv at $VENV_DIR"
    fi

    info "Installing researchpilot into $VENV_DIR (editable, zero external deps)..."
    local installed=false
    if command -v uv >/dev/null 2>&1; then
        if uv pip install --quiet --python "$VENV_PY" --no-build-isolation --no-deps -e "$RP_DIR" 2>/dev/null; then
            installed=true
        elif uv pip install --quiet --python "$VENV_PY" --no-deps -e "$RP_DIR" 2>/dev/null; then
            installed=true
        fi
    fi

    if ! $installed && "$VENV_PY" -m pip --version >/dev/null 2>&1; then
        if "$VENV_PY" -m pip install --quiet --no-build-isolation --no-deps -e "$RP_DIR" 2>/dev/null; then
            installed=true
        elif "$VENV_PY" -m pip install --quiet --no-deps -e "$RP_DIR" 2>/dev/null; then
            installed=true
        fi
    fi

    if ! $installed; then
        # Pure-stdlib offline fallback: register a .pth file inside the isolated venv
        warning "Build backend unavailable offline; falling back to venv .pth registration"
        "$VENV_PY" - "$RP_DIR" <<'PY'
import site, sys
from pathlib import Path

rp_dir = str(Path(sys.argv[1]).resolve())
site_dirs = site.getsitepackages()
target = Path(site_dirs[0]) / "researchpilot_dotfiles.pth"
target.write_text(rp_dir + "\n", encoding="utf-8")
PY
    fi

    local import_path
    import_path="$(cd / && "$VENV_PY" -c 'import researchpilot; print(researchpilot.__file__)')"
    local resolved_rp
    resolved_rp="$(cd "$RP_DIR" && pwd -P)"
    case "$import_path" in
        "$resolved_rp"/*)
            success "Verified venv import: $import_path"
            ;;
        *)
            error "venv imported researchpilot from unexpected path: $import_path (expected under $resolved_rp)"
            return 1
            ;;
    esac
}

link_skill() {
    local src="$1"
    local dst="$2"
    local name
    name="$(basename "$dst")"

    if [ ! -d "$src" ] || [ ! -f "$src/SKILL.md" ]; then
        error "Skill source missing or invalid: $src"
        return 1
    fi

    local resolved_src
    resolved_src="$(cd "$src" && pwd -P)"

    if [ -L "$dst" ]; then
        local current_target
        current_target="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$dst")"
        if [ "$current_target" = "$resolved_src" ]; then
            if $DRY_RUN; then
                info "[dry-run] Skill '$name' already symlinked: $dst -> $resolved_src (no-op)"
            else
                success "Skill '$name' already linked: $dst -> $resolved_src"
            fi
            return 0
        fi
        if $DRY_RUN; then
            info "[dry-run] Would update symlink $dst (was -> $current_target, new -> $resolved_src)"
            return 0
        fi
        rm "$dst"
        ln -s "$resolved_src" "$dst"
        success "Updated skill symlink: $dst -> $resolved_src"
        return 0
    fi

    if [ -e "$dst" ]; then
        local backup="${dst}.bak.$(date +%Y%m%d-%H%M%S)"
        if $DRY_RUN; then
            info "[dry-run] Would back up existing $dst -> $backup and symlink $dst -> $resolved_src"
            return 0
        fi
        mv "$dst" "$backup"
        warning "Backed up existing skill directory to $backup"
    else
        if $DRY_RUN; then
            info "[dry-run] Would symlink $dst -> $resolved_src"
            return 0
        fi
    fi

    mkdir -p "$(dirname "$dst")"
    ln -s "$resolved_src" "$dst"
    success "Linked skill '$name': $dst -> $resolved_src"
}

install_skills() {
    link_skill "$ULTRARESEARCH_SRC" "$ULTRARESEARCH_DST"

    if $WITH_METHODOLOGICAL_SKILLS; then
        local plugin_skills_dir="$RP_DIR/plugin/skills"
        if [ -d "$plugin_skills_dir" ]; then
            local skill_dir
            for skill_dir in "$plugin_skills_dir"/*; do
                if [ -d "$skill_dir" ] && [ -f "$skill_dir/SKILL.md" ]; then
                    link_skill "$skill_dir" "$SKILLS_DIR/$(basename "$skill_dir")"
                fi
            done
        fi
    fi
}

merge_mcp_config() {
    local mode="apply"
    $DRY_RUN && mode="dry-run"

    python3 - "$MCP_CONFIG" "$MCP_PYTHON" "$RP_DIR" "$mode" <<'PY'
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

config_path = Path(sys.argv[1])
python_cmd = sys.argv[2]
rp_dir = str(Path(sys.argv[3]).resolve())
mode = sys.argv[4]

if config_path.exists():
    raw_existing = config_path.read_text(encoding="utf-8")
    try:
        existing = json.loads(raw_existing)
    except json.JSONDecodeError as exc:
        print(f"[ERROR]   Existing {config_path} is not valid JSON: {exc}", file=sys.stderr)
        raise SystemExit(1)
    if not isinstance(existing, dict):
        print(f"[ERROR]   Existing {config_path} root must be a JSON object", file=sys.stderr)
        raise SystemExit(1)
else:
    raw_existing = ""
    existing = {}

servers = existing.get("mcpServers")
if servers is None:
    servers = {}
elif not isinstance(servers, dict):
    print(f"[ERROR]   'mcpServers' in {config_path} must be a JSON object", file=sys.stderr)
    raise SystemExit(1)

# Preserve any non-PYTHONPATH user-supplied env keys already on researchpilot
prev_entry = servers.get("researchpilot")
prev_env = prev_entry.get("env", {}) if isinstance(prev_entry, dict) else {}
merged_env = {
    k: v for k, v in prev_env.items()
    if isinstance(k, str) and isinstance(v, str) and k != "PYTHONPATH"
}
merged_env["PYTHONPATH"] = rp_dir

new_entry = {
    "type": "local",
    "command": python_cmd,
    "args": ["-m", "researchpilot.mcp_server"],
    "env": merged_env,
    "tools": ["*"],
}

merged = dict(existing)
merged_servers = dict(servers)
merged_servers["researchpilot"] = new_entry
merged["mcpServers"] = merged_servers

rendered = json.dumps(merged, indent=2) + "\n"
unchanged = config_path.exists() and (existing == merged)
other_servers = [k for k in merged_servers if k != "researchpilot"]

if mode == "dry-run":
    if unchanged:
        print(f"[INFO]    [dry-run] {config_path} already up to date (no-op)")
    else:
        action = "update" if config_path.exists() else "create"
        print(f"[INFO]    [dry-run] Would {action} {config_path} (preserving: {other_servers or ['none']})")
        if config_path.exists():
            print(f"[INFO]    [dry-run] Would back up existing file to {config_path}.bak.<timestamp>")
        print("[INFO]    [dry-run] Planned mcpServers.researchpilot entry:")
        print(json.dumps({"researchpilot": new_entry}, indent=2))
    raise SystemExit(0)

if unchanged:
    print(f"[✓]      {config_path} already has matching researchpilot MCP entry (no-op)")
    raise SystemExit(0)

config_path.parent.mkdir(parents=True, exist_ok=True)
if config_path.exists():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = config_path.parent / f"{config_path.name}.bak.{stamp}"
    shutil.copy2(config_path, backup)
    print(f"[INFO]    Backed up existing config to {backup}")

# Atomic write via sibling file in the same directory (never /tmp)
tmp_path = config_path.parent / f".{config_path.name}.tmp.{os.getpid()}"
try:
    tmp_path.write_text(rendered, encoding="utf-8")
    os.replace(tmp_path, config_path)
finally:
    if tmp_path.exists():
        tmp_path.unlink()

preserved_note = f" (preserved: {', '.join(other_servers)})" if other_servers else ""
print(f"[✓]      Registered researchpilot MCP server in {config_path}{preserved_note}")
PY
}

run_check() {
    local failures=0

    info "Checking ResearchPilot installation..."
    if check_python_version; then
        success "python3: $(python3 --version 2>&1)"
    else
        failures=$((failures + 1))
    fi

    if $USE_VENV; then
        if [ -x "$VENV_PY" ]; then
            local check_import
            if check_import="$(cd / && "$VENV_PY" -c 'import researchpilot, researchpilot.mcp_server; print(researchpilot.__file__)' 2>/dev/null)"; then
                local resolved_rp
                resolved_rp="$(cd "$RP_DIR" && pwd -P)"
                case "$check_import" in
                    "$resolved_rp"/*)
                        success "venv ready: $VENV_DIR ($check_import)"
                        ;;
                    *)
                        warning "venv imports researchpilot from different path: $check_import (expected under $resolved_rp)"
                        failures=$((failures + 1))
                        ;;
                esac
            else
                error "venv exists at $VENV_DIR but cannot import researchpilot"
                failures=$((failures + 1))
            fi
        else
            warning "venv not found at $VENV_DIR (run setup.sh to install)"
            failures=$((failures + 1))
        fi
    fi

    local resolved_src
    resolved_src="$(cd "$ULTRARESEARCH_SRC" && pwd -P)"
    if [ -L "$ULTRARESEARCH_DST" ]; then
        local current_target
        current_target="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$ULTRARESEARCH_DST")"
        if [ "$current_target" = "$resolved_src" ]; then
            success "ultraresearch skill linked: $ULTRARESEARCH_DST -> $resolved_src"
        else
            warning "ultraresearch symlink points elsewhere: $ULTRARESEARCH_DST -> $current_target (expected $resolved_src)"
            failures=$((failures + 1))
        fi
    elif [ -d "$ULTRARESEARCH_DST" ]; then
        warning "ultraresearch exists as non-symlink directory at $ULTRARESEARCH_DST (run setup.sh to back up & symlink)"
        failures=$((failures + 1))
    else
        warning "ultraresearch skill not installed at $ULTRARESEARCH_DST"
        failures=$((failures + 1))
    fi

    if ! python3 - "$MCP_CONFIG" "$MCP_PYTHON" "$RP_DIR" <<'PY'
import json
import sys
from pathlib import Path

config_path = Path(sys.argv[1])
expected_py = sys.argv[2]
expected_rp = str(Path(sys.argv[3]).resolve())

if not config_path.exists():
    print(f"[WARNING] MCP config not found: {config_path}")
    raise SystemExit(1)

try:
    data = json.loads(config_path.read_text(encoding="utf-8"))
except json.JSONDecodeError as exc:
    print(f"[ERROR]   Invalid JSON in {config_path}: {exc}", file=sys.stderr)
    raise SystemExit(1)

servers = data.get("mcpServers") if isinstance(data, dict) else None
entry = servers.get("researchpilot") if isinstance(servers, dict) else None
if not isinstance(entry, dict):
    print(f"[WARNING] mcpServers.researchpilot missing in {config_path}")
    raise SystemExit(1)

cmd = entry.get("command")
args = entry.get("args")
py_path = (entry.get("env") or {}).get("PYTHONPATH")
if args != ["-m", "researchpilot.mcp_server"]:
    print(f"[WARNING] Unexpected MCP args in {config_path}: {args}")
    raise SystemExit(1)

if cmd == expected_py and py_path == expected_rp:
    print(f"[✓]      MCP server registered cleanly in {config_path} ({cmd})")
    raise SystemExit(0)

print(f"[WARNING] MCP entry points to different target (command={cmd}, PYTHONPATH={py_path}; expected command={expected_py}, PYTHONPATH={expected_rp})")
raise SystemExit(1)
PY
    then
        failures=$((failures + 1))
    fi

    # Report optional env vars without ever displaying values
    local var
    for var in RESEARCHPILOT_EMAIL OPENALEX_API_KEY S2_API_KEY OPENREVIEW_TOKEN; do
        if [ -n "${!var:-}" ]; then
            info "env $var: set"
        else
            info "env $var: unset (optional)"
        fi
    done

    if [ "$failures" -eq 0 ]; then
        success "All ResearchPilot checks passed."
        return 0
    else
        warning "$failures check(s) need attention. Run: $RP_DIR/setup.sh"
        return 1
    fi
}

run_uninstall() {
    info "Uninstalling ResearchPilot Copilot integration..."

    # Remove symlink(s) only when they point into this dotfiles copy
    local resolved_rp
    resolved_rp="$(cd "$RP_DIR" && pwd -P)"
    local candidates=("$ULTRARESEARCH_DST")
    if [ -d "$RP_DIR/plugin/skills" ]; then
        local d
        for d in "$RP_DIR/plugin/skills"/*; do
            [ -d "$d" ] && candidates+=("$SKILLS_DIR/$(basename "$d")")
        done
    fi

    local dst
    for dst in "${candidates[@]}"; do
        if [ -L "$dst" ]; then
            local target
            target="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$dst")"
            if [[ "$target" == "$resolved_rp"/* ]]; then
                if $DRY_RUN; then
                    info "[dry-run] Would remove symlink $dst -> $target"
                else
                    rm "$dst"
                    success "Removed symlink $dst"
                fi
            fi
        fi
    done

    if [ -f "$MCP_CONFIG" ]; then
        local mode="apply"
        $DRY_RUN && mode="dry-run"
        python3 - "$MCP_CONFIG" "$mode" <<'PY'
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

config_path = Path(sys.argv[1])
mode = sys.argv[2]

data = json.loads(config_path.read_text(encoding="utf-8"))
servers = data.get("mcpServers") if isinstance(data, dict) else None
if not isinstance(servers, dict) or "researchpilot" not in servers:
    print(f"[INFO]    researchpilot entry not present in {config_path} (no-op)")
    raise SystemExit(0)

if mode == "dry-run":
    print(f"[INFO]    [dry-run] Would remove mcpServers.researchpilot from {config_path} (with backup)")
    raise SystemExit(0)

stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
backup = config_path.parent / f"{config_path.name}.bak.{stamp}"
shutil.copy2(config_path, backup)
print(f"[INFO]    Backed up {config_path} to {backup}")

del servers["researchpilot"]
tmp_path = config_path.parent / f".{config_path.name}.tmp.{os.getpid()}"
try:
    tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, config_path)
finally:
    if tmp_path.exists():
        tmp_path.unlink()
print(f"[✓]      Removed researchpilot from {config_path}")
PY
    fi

    if $USE_VENV && [ -d "$VENV_DIR" ]; then
        if $DRY_RUN; then
            info "[dry-run] Would remove venv at $VENV_DIR"
        else
            rm -rf "$VENV_DIR"
            success "Removed venv at $VENV_DIR"
        fi
    fi
}

main() {
    if $CHECK_ONLY; then
        run_check
        exit $?
    fi

    check_python_version

    if $UNINSTALL; then
        run_uninstall
        exit 0
    fi

    if $DRY_RUN; then
        info "Dry-run mode — no files will be created or modified."
    fi

    install_venv
    install_skills
    merge_mcp_config

    if $DRY_RUN; then
        info "Dry-run complete. Re-run without --dry-run to apply."
    else
        success "ResearchPilot setup complete."
        info "Verify anytime with: $RP_DIR/setup.sh --check"
        info "Optional: export RESEARCHPILOT_EMAIL='you@example.com' for OpenAlex/CrossRef polite pool."
    fi
}

main
