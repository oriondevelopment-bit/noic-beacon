#!/bin/sh
# Non-destructive firewall status for NOIC Beacon (grok-spot package).
exec "$(dirname "$0")/grok-spot-firewall.sh" --status "$@"
