#!/bin/bash
# 1-click macOS launcher. Double-click in Finder.
# Opens http://127.0.0.1:8760/ in your default browser. No terminal commands to type.
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
echo "NOIC Beacon installer"
echo "Opening http://127.0.0.1:8760/  (Ctrl+C in this window stops it)"
exec "$ROOT/noic-beacon-installer" "$@"
