#!/bin/sh
# Creates a dedicated encrypted private key locally; never installs remote trust.
set -eu
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
KEY="$HOME/.ssh/llm-control-center_ed25519"
if [ ! -e "$KEY" ]; then
    ssh-keygen -t ed25519 -a 64 -f "$KEY" -C llm-control-center
fi
DEST="$HOME/.ssh/llm-control-center.conf"
SOURCE="$(dirname -- "$0")/ssh-config.example"
if [ -e "$DEST" ]; then
    cmp -s "$SOURCE" "$DEST" || { printf '%s\n' 'Existing alias file differs; refusing to overwrite.'; exit 1; }
else
    cp "$SOURCE" "$DEST"
    chmod 600 "$DEST"
fi
printf '%s\n' 'Add this line once near the top of ~/.ssh/config:' 'Include ~/.ssh/llm-control-center.conf' 'Verify host fingerprints before installing the public key. See REMOTE_PROVISIONING.md.'
