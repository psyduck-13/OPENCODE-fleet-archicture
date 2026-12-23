#!/bin/sh
set -eu
exec python3 "$(dirname -- "$0")/install-colibri-user-service.py" --machine i9 "$@"
