#!/usr/bin/env bash
# ==============================================================================
# sync-ollama-models.sh — Manage & sync desired Ollama models on any Fleet v2 node
#
# Edit DESIRED_MODELS below (or config/fleet.json -> default_models) to control
# which models should be installed on this laptop.
#
# Usage:
#   ./sync-ollama-models.sh                 # Compare installed vs desired, pull missing models
#   ./sync-ollama-models.sh --dry-run       # Show diff only (no download or deletion)
#   ./sync-ollama-models.sh --prune         # Also offer to delete extra models not in list
#   ./sync-ollama-models.sh --add <model>   # Pull one extra model immediately
#   ./sync-ollama-models.sh --remove <model># Delete one model immediately
# ==============================================================================
set -euo pipefail

# >>> EDIT YOUR DESIRED MODEL LIST HERE <<<
DESIRED_MODELS=(
  "qwen2.5-coder:14b"
  "qwen3:14b"
  "gpt-oss:20b"
  "gemma4:12b"
  "devstral-small-2:24b"
)

DRY_RUN=0
PRUNE=0
YES=0
ADD_MODEL=""
REMOVE_MODEL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --prune) PRUNE=1; shift ;;
    -y|--yes) YES=1; shift ;;
    --add) ADD_MODEL="${2:?--add requires a model name}"; shift 2 ;;
    --remove) REMOVE_MODEL="${2:?--remove requires a model name}"; shift 2 ;;
    -h|--help)
      sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 1 ;;
  esac
done

if ! command -v ollama >/dev/null 2>&1; then
  echo "Error: 'ollama' is not installed on this machine." >&2
  exit 1
fi

ensure_ollama_running() {
  if ! ollama list >/dev/null 2>&1; then
    # Auto-detect if Ollama is bound to a non-loopback IP (e.g. ZeroTier)
    local bound
    bound="$(ss -tln 2>/dev/null | awk '/:11434[[:space:]]/ {print $4}' | head -n1 || true)"
    if [[ -n "$bound" && "$bound" != "0.0.0.0:11434" && "$bound" != "[::]:11434" && "$bound" != "*:11434" ]]; then
      export OLLAMA_HOST="http://${bound}"
      echo "[INFO] Detected Ollama listening on ${OLLAMA_HOST}"
    fi
  fi
  if ! ollama list >/dev/null 2>&1; then
    echo "[INFO] Ollama server is not responding — attempting to start ollama.service..."
    if command -v systemctl >/dev/null 2>&1; then
      sudo systemctl start ollama.service || systemctl --user start ollama.service || true
      sleep 2.0
    fi
  fi
  if ! ollama list >/dev/null 2>&1; then
    echo "Error: Could not connect to Ollama server (OLLAMA_HOST=${OLLAMA_HOST:-default}). Start it first and retry." >&2
    exit 1
  fi
}

ensure_ollama_running

if [[ -n "$ADD_MODEL" ]]; then
  echo "[ADD] Pulling ${ADD_MODEL}..."
  if [[ "$DRY_RUN" -eq 0 ]]; then
    ollama pull "$ADD_MODEL"
  fi
  exit 0
fi

if [[ -n "$REMOVE_MODEL" ]]; then
  echo "[REMOVE] Deleting ${REMOVE_MODEL}..."
  if [[ "$DRY_RUN" -eq 0 ]]; then
    ollama rm "$REMOVE_MODEL"
  fi
  exit 0
fi

# Read currently installed models (strip header row, take column 1)
mapfile -t INSTALLED < <(ollama list | awk 'NR>1 && $1 != "" {print $1}' | sort -u)

in_list() {
  local needle="$1"; shift
  local item
  for item in "$@"; do
    [[ "$item" == "$needle" ]] && return 0
  done
  return 1
}

MISSING=()
KEPT=()
EXTRA=()

for m in "${DESIRED_MODELS[@]}"; do
  if [[ ${#INSTALLED[@]} -gt 0 ]] && in_list "$m" "${INSTALLED[@]}"; then
    KEPT+=("$m")
  else
    MISSING+=("$m")
  fi
done

for m in "${INSTALLED[@]}"; do
  if ! in_list "$m" "${DESIRED_MODELS[@]}"; then
    EXTRA+=("$m")
  fi
done

echo "=== Ollama Model Sync Summary ==="
echo "  Installed & desired (keep): ${#KEPT[@]}"
for m in "${KEPT[@]}"; do echo "    [OK]      $m"; done

echo "  Missing (to download):      ${#MISSING[@]}"
for m in "${MISSING[@]}"; do echo "    [PULL]    $m"; done

echo "  Extra (not in desired):     ${#EXTRA[@]}"
for m in "${EXTRA[@]}"; do echo "    [EXTRA]   $m"; done
echo ""

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] No changes made."
  exit 0
fi

if [[ ${#MISSING[@]} -gt 0 ]]; then
  for m in "${MISSING[@]}"; do
    echo ">>> Pulling ${m}..."
    ollama pull "$m"
  done
else
  echo "All desired models are already installed!"
fi

if [[ ${#EXTRA[@]} -gt 0 ]]; then
  if [[ "$PRUNE" -eq 1 ]]; then
    DO_PRUNE=0
    if [[ "$YES" -eq 1 ]]; then
      DO_PRUNE=1
    else
      read -rp "Delete the ${#EXTRA[@]} extra model(s) listed above? [y/N]: " ANS
      [[ "$ANS" =~ ^[Yy]$ ]] && DO_PRUNE=1
    fi
    if [[ "$DO_PRUNE" -eq 1 ]]; then
      for m in "${EXTRA[@]}"; do
        echo ">>> Removing ${m}..."
        ollama rm "$m"
      done
    else
      echo "Skipped deleting extra models."
    fi
  else
    echo "Tip: run './sync-ollama-models.sh --prune' to remove extra models not in your list."
  fi
fi

echo ""
echo "Done! Current installed models:"
ollama list
