#!/bin/sh
# Install NOIC Beacon (grok-spot package) on a rooted Echo Spot 1st gen (VN94DQ / rook)
# or any Alpine / systemd Linux host used as a dry-run target.
#
# This script does NOT unlock, root, or flash the device.
# Unlocking a stock Spot carries a real brick risk. Read the README first.

set -eu

PREFIX="${PREFIX:-/opt/grok-spot}"
ETC_DIR="${ETC_DIR:-/etc/grok-spot}"
VAR_DIR="${VAR_DIR:-/var/lib/grok-spot}"
LOG_DIR="${LOG_DIR:-/var/log/grok-spot}"
REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="${PYTHON:-python3}"

echo "NOIC Beacon installer (grok-spot package)"
echo "  repo:    $REPO_DIR"
echo "  prefix:  $PREFIX"
echo
echo "WARNING: This helper assumes the Echo Spot is already unlocked and running"
echo "Linux (for example TECHO5 Spot / Alpine). It will not run amonet-rook."
echo

need_cmd() {
    if ! command -v "$1" >/dev/null 2>&1; then
        echo "missing required command: $1" >&2
        exit 1
    fi
}

need_cmd "$PYTHON"

mkdir -p "$PREFIX" "$ETC_DIR" "$VAR_DIR" "$LOG_DIR"

if [ ! -d "$PREFIX/.venv" ]; then
    "$PYTHON" -m venv "$PREFIX/.venv"
fi

# shellcheck disable=SC1091
. "$PREFIX/.venv/bin/activate"
pip install --upgrade pip
pip install "$REPO_DIR[ui]"

if [ ! -f "$ETC_DIR/config.yaml" ]; then
    cp "$REPO_DIR/config.example.yaml" "$ETC_DIR/config.yaml"
    echo "wrote $ETC_DIR/config.yaml — edit persona, wake backend, and audio devices"
fi

if [ ! -f "$ETC_DIR/grok-spot.env" ]; then
    cp "$REPO_DIR/.env.example" "$ETC_DIR/grok-spot.env"
    chmod 600 "$ETC_DIR/grok-spot.env"
    echo "wrote $ETC_DIR/grok-spot.env — add XAI_API_KEY before starting the service"
fi

# LAN-only IoT discovery helper (UDP from RFC1918 only). Never opens SSH.
install -m 0755 "$REPO_DIR/os/firewall/allow-lan-iot-discovery.sh" "$PREFIX/allow-lan-iot-discovery.sh" 2>/dev/null \
    || cp "$REPO_DIR/os/firewall/allow-lan-iot-discovery.sh" "$PREFIX/allow-lan-iot-discovery.sh"
# Best-effort apply on this host; missing iptables is not an install failure.
sh "$PREFIX/allow-lan-iot-discovery.sh" --apply >/dev/null 2>&1 || true
if [ -d /etc/local.d ]; then
    install -m 0755 "$REPO_DIR/os/overlay/etc/local.d/grok-spot-lan-iot.start" /etc/local.d/grok-spot-lan-iot.start 2>/dev/null || true
fi

# Echo Spot defaults: enable hardware mute hook and prefer openWakeWord when present.
if grep -q "echo_spot: false" "$ETC_DIR/config.yaml" 2>/dev/null; then
    sed -i.bak 's/echo_spot: false/echo_spot: true/' "$ETC_DIR/config.yaml" || true
fi

if [ -d /run/openrc ] || [ -x /sbin/openrc ]; then
    install -m 0755 "$REPO_DIR/deploy/openrc/grok-spot" /etc/init.d/grok-spot
    rc-update add grok-spot default || true
    echo "installed OpenRC service: rc-service grok-spot start"
elif command -v systemctl >/dev/null 2>&1; then
    if ! id grokspot >/dev/null 2>&1; then
        useradd --system --home "$VAR_DIR" --shell /usr/sbin/nologin grokspot || true
    fi
    chown -R grokspot:grokspot "$VAR_DIR" "$LOG_DIR" || true
    install -m 0644 "$REPO_DIR/deploy/systemd/grok-spot.service" /etc/systemd/system/grok-spot.service
    systemctl daemon-reload
    systemctl enable grok-spot.service
    echo "installed systemd service: systemctl start grok-spot"
else
    echo "no OpenRC or systemd detected; start manually with:"
    echo "  $PREFIX/.venv/bin/grok-spot --config $ETC_DIR/config.yaml --headless"
fi

echo
echo "Done. Set XAI_API_KEY in $ETC_DIR/grok-spot.env, then start the service."
echo "Desktop dry-run (no hardware): grok-spot --ptt"
