#!/usr/bin/env bash
# 1-click Linux launcher for the NOIC Beacon installer GUI (http://127.0.0.1:8760/).
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "$ROOT/noic-beacon-installer" "$@"
