#!/bin/sh
# Thin wrapper so `scripts/` and `os/firewall/` stay in sync.
# Canonical helper: os/firewall/allow-lan-iot-discovery.sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec sh "$SCRIPT_DIR/../os/firewall/allow-lan-iot-discovery.sh" "$@"
