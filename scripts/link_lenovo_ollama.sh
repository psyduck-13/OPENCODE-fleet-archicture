#!/usr/bin/env bash
# ==============================================================================
# link_lenovo_ollama.sh
#
# Links Ollama endpoints & OpenAI-compatible APIs on Lenovo i7, Lenovo i9, and
# Lenovo GPU 2 alongside existing Colibri services without disturbing Colibri.
#
# What this script does:
#   1. Verifies SSH + Ollama installation on each selected Lenovo laptop.
#   2. Configures /etc/systemd/system/ollama.service.d/90-local-llm.conf on
#      each Lenovo so Ollama listens on ZeroTier (0.0.0.0:11434) with safe
#      16K context, single-model VRAM/RAM limits, and 5m keep-alive.
#   3. Configures passwordless sudoers (/etc/sudoers.d/llm-ollama-ctl) for
#      `systemctl start|stop|restart|status|show ollama.service` so llm-status
#      and local-fleet can toggle Colibri <-> Ollama remotely.
#   4. If UFW is active on a Lenovo host, allows TCP/11434 only from the
#      ZeroTier subnet (10.206.180.0/24).
#   5. Optionally switches active backend (--switch ollama | colibri) cleanly
#      stopping the other backend first so VRAM/RAM never collide.
#   6. Probes each Lenovo's Ollama API over ZeroTier (/api/tags & /v1/models)
#      to auto-discover installed models.
#   7. Registers `lenovo-i7-ollama`, `lenovo-i9-ollama`, and
#      `lenovo-gpu-2-ollama` alongside the existing `*-colibri` providers in:
#        - /home/dum-e/LLM-Benchmark/opencode.json
#        - ~/.config/opencode/opencode.json (if present)
#      and writes .control-center/lenovo-backends.json for dual-backend tracking.
#
# Usage:
#   ./scripts/link_lenovo_ollama.sh
#   ./scripts/link_lenovo_ollama.sh --hosts i7,gpu2
#   ./scripts/link_lenovo_ollama.sh --switch ollama
#   ./scripts/link_lenovo_ollama.sh --switch colibri
#   ./scripts/link_lenovo_ollama.sh --pull qwen2.5-coder:14b
#   ./scripts/link_lenovo_ollama.sh --skip-remote
#   ./scripts/link_lenovo_ollama.sh --dry-run
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_OPENCODE="${PROJECT_ROOT}/opencode.json"
GLOBAL_OPENCODE="${HOME}/.config/opencode/opencode.json"
BACKENDS_FILE="${PROJECT_ROOT}/.control-center/lenovo-backends.json"
ZEROTIER_SUBNET="${ZEROTIER_SUBNET:-10.206.180.0/24}"
OLLAMA_PORT="${OLLAMA_PORT:-11434}"
COLIBRI_PORT="${COLIBRI_PORT:-8000}"

# Slot metadata: slot -> "ssh_alias|zt_ip|display_name|colibri_provider|ollama_provider"
declare -A SLOT_META=(
  ["i7"]="lenovo-i7|10.206.180.162|Lenovo i7|lenovo-i7-colibri|lenovo-i7-ollama"
  ["i9"]="lenovo-i9|10.206.180.49|Lenovo i9|lenovo-i9-colibri|lenovo-i9-ollama"
  ["gpu2"]="lenovo-gpu-2|10.206.180.58|Lenovo GPU 2|lenovo-gpu-2-colibri|lenovo-gpu-2-ollama"
)

SELECTED_HOSTS="i7,i9,gpu2"
SWITCH_BACKEND=""
PULL_MODEL=""
SKIP_REMOTE=0
DRY_RUN=0

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $*"; }
log_ok()   { echo -e "${GREEN}[ OK ]${NC} $*"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_err()  { echo -e "${RED}[ERR ]${NC} $*" >&2; }

usage() {
  sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hosts)
      SELECTED_HOSTS="${2:?--hosts requires comma-separated slots (e.g. i7,i9,gpu2)}"
      shift 2
      ;;
    --switch)
      SWITCH_BACKEND="${2:?--switch requires 'ollama' or 'colibri'}"
      if [[ "$SWITCH_BACKEND" != "ollama" && "$SWITCH_BACKEND" != "colibri" ]]; then
        log_err "Invalid --switch value '$SWITCH_BACKEND'. Use 'ollama' or 'colibri'."
        exit 1
      fi
      shift 2
      ;;
    --pull)
      PULL_MODEL="${2:?--pull requires a model name (e.g. qwen2.5-coder:14b)}"
      shift 2
      ;;
    --skip-remote)
      SKIP_REMOTE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      log_err "Unknown option: $1"
      usage
      ;;
  esac
done

IFS=',' read -r -a SLOTS <<< "$SELECTED_HOSTS"
for s in "${SLOTS[@]}"; do
  if [[ -z "${SLOT_META[$s]+x}" ]]; then
    log_err "Unknown slot '$s'. Valid slots: i7, i9, gpu2"
    exit 1
  fi
done

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] $*"
    return 0
  fi
  "$@"
}

# ------------------------------------------------------------------------------
# Step 1-4: Configure remote Lenovo hosts over SSH
# ------------------------------------------------------------------------------
configure_remote_host() {
  local slot="$1"
  local ssh_alias="$2"
  local zt_ip="$3"
  local display_name="$4"

  log_info "=== ${display_name} (${ssh_alias} · ${zt_ip}) ==="

  if ! ssh -o BatchMode=yes -o ConnectTimeout=5 "$ssh_alias" "true" 2>/dev/null; then
    log_warn "Cannot reach ${ssh_alias} via passwordless SSH. Skipping remote setup for ${display_name}."
    return 1
  fi
  log_ok "SSH connected to ${ssh_alias}"

  # Verify Ollama binary is installed
  if ! ssh -o BatchMode=yes -o ConnectTimeout=5 "$ssh_alias" "command -v ollama >/dev/null 2>&1"; then
    log_warn "Ollama binary not found on ${ssh_alias}. Install with: curl -fsSL https://ollama.com/install.sh | sh"
    return 1
  fi
  local ollama_ver
  ollama_ver="$(ssh -o BatchMode=yes "$ssh_alias" "ollama --version 2>&1" || true)"
  log_ok "Ollama detected on ${ssh_alias}: ${ollama_ver}"

  local remote_user
  remote_user="$(ssh -o BatchMode=yes "$ssh_alias" "whoami")"

  # Build remote configuration script (uses sudo -n first, falls back to interactive tty sudo)
  local remote_script
  remote_script="$(cat <<EOF
set -euo pipefail
SUDO="sudo"
if sudo -n true 2>/dev/null; then
  SUDO="sudo -n"
fi

echo "[remote] Installing /etc/systemd/system/ollama.service.d/90-local-llm.conf"
\$SUDO mkdir -p /etc/systemd/system/ollama.service.d
\$SUDO tee /etc/systemd/system/ollama.service.d/90-local-llm.conf >/dev/null <<'CONF'
[Service]
Environment="OLLAMA_HOST=0.0.0.0:${OLLAMA_PORT}"
Environment="OLLAMA_CONTEXT_LENGTH=16384"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_KEEP_ALIVE=5m"
CONF

echo "[remote] Installing passwordless sudoers rule /etc/sudoers.d/llm-ollama-ctl for ${remote_user}"
SYSTEMCTL_BIN="\$(command -v systemctl || echo /usr/bin/systemctl)"
TMP_SUDO="/tmp/llm-ollama-ctl.\$\$"
cat <<SUDOERS > "\$TMP_SUDO"
${remote_user} ALL=(root) NOPASSWD: \${SYSTEMCTL_BIN} start ollama.service, \${SYSTEMCTL_BIN} stop ollama.service, \${SYSTEMCTL_BIN} restart ollama.service, \${SYSTEMCTL_BIN} status ollama.service, \${SYSTEMCTL_BIN} show ollama.service
SUDOERS
\$SUDO visudo -cf "\$TMP_SUDO" >/dev/null
\$SUDO install -m 0440 -o root -g root "\$TMP_SUDO" /etc/sudoers.d/llm-ollama-ctl
rm -f "\$TMP_SUDO"

echo "[remote] Reloading systemd daemon"
\$SUDO systemctl daemon-reload

# Configure UFW if active: allow Ollama port ONLY from ZeroTier subnet
if command -v ufw >/dev/null 2>&1 && \$SUDO ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "[remote] UFW active: allowing ${OLLAMA_PORT}/tcp from ${ZEROTIER_SUBNET}"
  \$SUDO ufw allow from "${ZEROTIER_SUBNET}" to any port "${OLLAMA_PORT}" proto tcp comment "Ollama ZeroTier LLM cluster" >/dev/null
fi

# Prevent boot-time RAM/VRAM fight between Colibri and Ollama unless switched
COLIBRI_ACTIVE="\$(systemctl --user is-active llm-colibri.service 2>/dev/null || true)"
if [[ "${SWITCH_BACKEND}" == "ollama" ]]; then
  echo "[remote] Switching active backend -> Ollama (stopping Colibri first)"
  systemctl --user stop llm-colibri.service 2>/dev/null || true
  \$SUDO systemctl restart ollama.service
elif [[ "${SWITCH_BACKEND}" == "colibri" ]]; then
  echo "[remote] Switching active backend -> Colibri (stopping Ollama first)"
  \$SUDO systemctl stop ollama.service 2>/dev/null || true
  systemctl --user restart llm-colibri.service
else
  # Default: if Colibri is currently active, keep Ollama stopped so VRAM doesn't collide;
  # otherwise restart Ollama so the new 0.0.0.0:${OLLAMA_PORT} binding takes effect.
  if [[ "\$COLIBRI_ACTIVE" == "active" ]]; then
    echo "[remote] Colibri is currently active -> keeping Ollama configured (stopped until switched)"
    \$SUDO systemctl stop ollama.service 2>/dev/null || true
    \$SUDO systemctl disable ollama.service 2>/dev/null || true
  else
    echo "[remote] Colibri is inactive -> starting Ollama on 0.0.0.0:${OLLAMA_PORT}"
    \$SUDO systemctl restart ollama.service
  fi
fi
EOF
)"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] Would configure systemd drop-in, sudoers, UFW, and service state on ${ssh_alias}"
  else
    # Upload script over non-interactive stdin first, then execute with -t so sudo
    # can prompt cleanly on a real TTY if passwordless sudo is not yet configured.
    local remote_tmp="/tmp/link-ollama-${slot}-$$.sh"
    ssh -o BatchMode=yes -o ConnectTimeout=8 "$ssh_alias" "cat > '${remote_tmp}' && chmod 700 '${remote_tmp}'" <<< "$remote_script"
    ssh -t -o ConnectTimeout=8 "$ssh_alias" "bash '${remote_tmp}'; rc=\$?; rm -f '${remote_tmp}'; exit \$rc"
    log_ok "Remote Ollama configuration applied on ${display_name}"
  fi

  if [[ -n "$PULL_MODEL" ]]; then
    log_info "Pulling model '${PULL_MODEL}' on ${display_name}..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "  [dry-run] ssh ${ssh_alias} 'sudo systemctl start ollama.service && ollama pull ${PULL_MODEL}'"
    else
      ssh -o ConnectTimeout=8 "$ssh_alias" "sudo -n systemctl start ollama.service 2>/dev/null || true; ollama pull '${PULL_MODEL}'"
      log_ok "Pulled '${PULL_MODEL}' on ${display_name}"
    fi
  fi
}

if [[ "$SKIP_REMOTE" -eq 0 ]]; then
  for slot in "${SLOTS[@]}"; do
    IFS='|' read -r ssh_alias zt_ip display_name _ _ <<< "${SLOT_META[$slot]}"
    configure_remote_host "$slot" "$ssh_alias" "$zt_ip" "$display_name" || true
  done
else
  log_info "Skipping remote SSH configuration (--skip-remote)."
fi

# ------------------------------------------------------------------------------
# Step 5-7: Probe ZeroTier Ollama APIs, discover models, update opencode.json
#           and .control-center/lenovo-backends.json
# ------------------------------------------------------------------------------
log_info "Probing ZeroTier Ollama & Colibri endpoints and syncing OpenCode configuration..."

PYTHON_BIN="${PROJECT_ROOT}/.venv-control-center/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

"$PYTHON_BIN" - "$PROJECT_ROOT" "$PROJECT_OPENCODE" "$GLOBAL_OPENCODE" "$BACKENDS_FILE" "$SELECTED_HOSTS" "$OLLAMA_PORT" "$COLIBRI_PORT" "$SWITCH_BACKEND" "$DRY_RUN" <<'PYEOF'
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

project_root = Path(sys.argv[1])
project_opencode = Path(sys.argv[2])
global_opencode = Path(sys.argv[3])
backends_file = Path(sys.argv[4])
selected_slots = [s.strip() for s in sys.argv[5].split(",") if s.strip()]
ollama_port = int(sys.argv[6])
colibri_port = int(sys.argv[7])
switch_backend = sys.argv[8].strip()
dry_run = sys.argv[9] == "1"

SLOTS = {
    "i7": {
        "name": "Lenovo i7",
        "ssh_alias": "lenovo-i7",
        "ip": "10.206.180.162",
        "colibri_provider": "lenovo-i7-colibri",
        "ollama_provider": "lenovo-i7-ollama",
    },
    "i9": {
        "name": "Lenovo i9",
        "ssh_alias": "lenovo-i9",
        "ip": "10.206.180.49",
        "colibri_provider": "lenovo-i9-colibri",
        "ollama_provider": "lenovo-i9-ollama",
    },
    "gpu2": {
        "name": "Lenovo GPU 2",
        "ssh_alias": "lenovo-gpu-2",
        "ip": "10.206.180.58",
        "colibri_provider": "lenovo-gpu-2-colibri",
        "ollama_provider": "lenovo-gpu-2-ollama",
    },
}

DEFAULT_FALLBACK_MODELS = [
    "qwen2.5-coder:14b",
    "qwen3:14b",
    "gpt-oss:20b",
    "gemma4:12b",
]


def probe_ollama_models(ip: str, port: int) -> tuple[bool, list[str], str]:
    url = f"http://{ip}:{port}/api/tags"
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=3.0) as resp:
            if resp.status != 200:
                return False, [], f"HTTP {resp.status}"
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = [m.get("name") for m in data.get("models", []) if m.get("name")]
            return True, models, "reachable"
    except Exception as exc:
        return False, [], str(exc)


def probe_colibri_health(ip: str, port: int) -> bool:
    url = f"http://{ip}:{port}/health"
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=2.5) as resp:
            return 200 <= resp.status < 500
    except urllib.error.HTTPError as exc:
        # 401/403 still proves Colibri is listening on :8000
        return exc.code in (401, 403, 404)
    except Exception:
        return False


# Load existing backends metadata if present
existing_backends = {}
if backends_file.is_file():
    try:
        existing_backends = json.loads(backends_file.read_text(encoding="utf-8")).get("slots", {})
    except Exception:
        existing_backends = {}

discovered: dict[str, dict] = {}
for slot, meta in SLOTS.items():
    if slot not in selected_slots:
        if slot in existing_backends:
            discovered[slot] = existing_backends[slot]
        continue

    ollama_up, models, detail = probe_ollama_models(meta["ip"], ollama_port)
    colibri_up = probe_colibri_health(meta["ip"], colibri_port)

    prev = existing_backends.get(slot, {})
    prev_models = prev.get("ollama", {}).get("models", [])
    effective_models = models or prev_models or DEFAULT_FALLBACK_MODELS

    if switch_backend in ("ollama", "colibri"):
        active_backend = switch_backend
    elif ollama_up and not colibri_up:
        active_backend = "ollama"
    elif colibri_up:
        active_backend = "colibri"
    else:
        active_backend = prev.get("active_backend", "colibri")

    status_str = f"Ollama={'UP (' + str(len(models)) + ' models)' if ollama_up else 'DOWN (' + detail + ')'}, Colibri={'UP' if colibri_up else 'DOWN'}"
    print(f"  [{meta['name']}] {meta['ip']} -> {status_str} | active={active_backend}")
    if models:
        print(f"    Discovered Ollama models: {', '.join(models)}")

    discovered[slot] = {
        "name": meta["name"],
        "ssh_alias": meta["ssh_alias"],
        "ip": meta["ip"],
        "active_backend": active_backend,
        "colibri": {
            "provider": meta["colibri_provider"],
            "base_url": f"http://{meta['ip']}:{colibri_port}/v1",
            "service_unit": "llm-colibri.service",
            "service_scope": "user",
            "reachable": colibri_up,
        },
        "ollama": {
            "provider": meta["ollama_provider"],
            "base_url": f"http://{meta['ip']}:{ollama_port}/v1",
            "api_url": f"http://{meta['ip']}:{ollama_port}",
            "service_unit": "ollama.service",
            "service_scope": "system",
            "reachable": ollama_up,
            "models": effective_models,
        },
    }


def build_ollama_provider_block(slot_info: dict) -> dict:
    models_map = {}
    for m in slot_info["ollama"]["models"]:
        models_map[m] = {
            "name": f"{m} ({slot_info['name']} Ollama)",
            "capabilities": {
                "tools": True,
                "input": ["text"],
                "output": ["text"],
            },
            "limit": {
                "context": 16384,
                "output": 4096,
            },
        }
    return {
        "name": f"{slot_info['name']} Ollama (ZeroTier)",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {
            "baseURL": slot_info["ollama"]["base_url"],
            "apiKey": "ollama",
        },
        "models": models_map,
    }


def update_opencode_file(path: Path) -> None:
    if not path.is_file():
        print(f"  [SKIP] {path} does not exist")
        return
    cfg = json.loads(path.read_text(encoding="utf-8"))
    providers = cfg.setdefault("providers", {})
    changed = []
    for slot in selected_slots:
        info = discovered[slot]
        pname = info["ollama"]["provider"]
        providers[pname] = build_ollama_provider_block(info)
        changed.append(f"{pname} ({len(info['ollama']['models'])} models)")
    if dry_run:
        print(f"  [dry-run] Would update {path}: {', '.join(changed)}")
        return
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    print(f"  [ OK ] Updated {path}: {', '.join(changed)}")


update_opencode_file(project_opencode)
update_opencode_file(global_opencode)

payload = {
    "version": 1,
    "updated_epoch": time.time(),
    "slots": discovered,
}
if dry_run:
    print(f"  [dry-run] Would write {backends_file}")
else:
    backends_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = backends_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(backends_file)
    print(f"  [ OK ] Wrote {backends_file}")
PYEOF

echo ""
log_ok "Done! Both Colibri (:8000) and Ollama (:11434) providers are now registered side-by-side."
echo "  • Switch all 3 Lenovos to Ollama:  ./scripts/link_lenovo_ollama.sh --switch ollama"
echo "  • Switch back to Colibri:          ./scripts/link_lenovo_ollama.sh --switch colibri"
echo "  • Refresh discovered models only:  ./scripts/link_lenovo_ollama.sh --skip-remote"
echo "  • Reload OpenCode config:          opencode reload"
