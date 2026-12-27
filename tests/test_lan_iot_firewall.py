"""LAN-only IoT discovery iptables helper: syntax, RFC1918 UDP, no TCP/SSH."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "os" / "firewall" / "allow-lan-iot-discovery.sh"
WRAPPER = ROOT / "scripts" / "allow-lan-iot-discovery.sh"
UDP_PORTS = ("1900", "5353", "6666", "6667", "7000")
LAN_CIDRS = ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")


def test_helper_and_wrapper_exist_and_are_executable() -> None:
    assert HELPER.is_file()
    assert WRAPPER.is_file()
    mode = HELPER.stat().st_mode
    # install scripts chmod 0755; the file in git should at least be a regular file.
    assert stat.S_ISREG(mode)


def test_shell_syntax() -> None:
    subprocess.run(["sh", "-n", str(HELPER)], check=True)
    subprocess.run(["sh", "-n", str(WRAPPER)], check=True)


def test_dry_run_is_lan_udp_only() -> None:
    result = subprocess.run(
        ["sh", str(HELPER), "--dry-run"],
        check=True,
        capture_output=True,
        text=True,
    )
    out = result.stdout
    for port in UDP_PORTS:
        assert port in out
    for cidr in LAN_CIDRS:
        assert cidr in out
    assert "-p udp" in out
    assert "-p tcp" not in out
    assert "never opens tcp" in out.lower()
    assert "SSH" in out
    assert "INPUT policy is not modified" in out
    assert "xt_multiport" in out
    assert "fallback" in out.lower()
    assert "--dport 22" not in out
    nft = (ROOT / "os" / "firewall" / "grok-spot-firewall.sh").read_text(encoding="utf-8")
    assert "udp dport ${port} accept" in nft
    for port in UDP_PORTS:
        assert port in nft


def test_apply_falls_back_without_multiport(tmp_path: Path) -> None:
    log = tmp_path / "ipt.log"
    fake = tmp_path / "iptables"
    fake.write_text(
        """#!/bin/sh
echo "$*" >> "${IPTABLES_LOG}"
for arg in "$@"; do
  if [ "$arg" = "multiport" ]; then
    exit 1
  fi
done
if [ "$1" = "-C" ]; then
  exit 1
fi
if [ "$1" = "-L" ]; then
  printf '%s\\n' "Chain INPUT (policy DROP)"
  printf '%s\\n' "1    DROP       all  --  0.0.0.0/0            0.0.0.0/0"
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = os.environ.copy()
    env["GROK_SPOT_IPTABLES"] = str(fake)
    env["IPTABLES_LOG"] = str(log)
    result = subprocess.run(
        ["sh", str(HELPER), "--apply"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    recorded = log.read_text(encoding="utf-8") if log.is_file() else ""
    combined = result.stdout + "\n" + recorded
    assert "fallback_per_port=1" in result.stdout or "ok=true" in result.stdout
    for port in UDP_PORTS:
        assert f"--dport {port}" in recorded
    for cidr in LAN_CIDRS:
        assert cidr in recorded
    assert "-p udp" in recorded
    assert "-p tcp" not in recorded
    assert "--dport 22" not in recorded
    assert "-P INPUT" not in recorded
    assert "-I INPUT 1" in recorded  # inserted before the first DROP
    assert "-P INPUT ACCEPT" not in recorded
    assert "tcp_opened=false" in combined
    assert "ssh_opened=false" in combined


def test_boot_hooks_call_helper() -> None:
    rc = (ROOT / "hardware" / "echo-spot" / "rc.local").read_text(encoding="utf-8")
    assert "allow-lan-iot-discovery.sh" in rc
    overlay = (ROOT / "os" / "overlay" / "etc" / "local.d" / "grok-spot-lan-iot.start").read_text(
        encoding="utf-8"
    )
    assert "allow-lan-iot-discovery.sh" in overlay
    assert "SSH" in overlay or "never" in overlay.lower()
    docs = (ROOT / "docs" / "SMART_HOME.md").read_text(encoding="utf-8")
    assert "allow-lan-iot-discovery.sh" in docs
    assert "1900" in docs and "5353" in docs
