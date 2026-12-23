#!/bin/sh
set -eu
COLI_API_KEY=$(cat "$HOME/.config/colibri/api.key")
test -n "$COLI_API_KEY"
export COLI_API_KEY
set -- serve --model "$HOME/colibri-models/qwen36-35b" --model-id qwen36-35b --ctx 16384 --port 8000 --kv-slots 1
case "$USER" in
prateek-srivastava)
 export COLI_VULKAN=1 COLI_VK_SHADERS="$PWD/c/shaders"
 exec ./c/coli "$@" --host 10.206.180.162 --gpu auto --auto-tier ;;
dum-e) exec ./c/coli "$@" --host 10.206.180.49 --gpu none ;;
*) exit 1 ;;
esac
