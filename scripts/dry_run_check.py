#!/usr/bin/env python3
"""Package dry-run: installer, splash, settings hitboxes, companion, no secrets."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from grok_spot.firewall import FirewallEngine, FirewallPolicy  # noqa: E402
from grok_spot.installer.engine import WAIVER_LABEL, InstallerEngine  # noqa: E402
from grok_spot.installer.plan import InstallAnswers, dry_run  # noqa: E402
from grok_spot.installer_coach import sanitize_snapshot  # noqa: E402
from grok_spot.pqe import UnconfiguredProvider, build_provider  # noqa: E402
from grok_spot.splash import render_splash_bgra  # noqa: E402
from grok_spot.spot_settings import MAIN_HITS, hit_test  # noqa: E402
from grok_spot.webui import static_bytes  # noqa: E402


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="grok-spot-dry-") as tmp:
        plan = dry_run(
            InstallAnswers(wifi_ssid="demo", wifi_psk="demo", api_key="sk-demo-not-real"),
            work_dir=Path(tmp) / "work",
        )
        print(json.dumps({"work_dir": plan.work_dir, "steps": [s["id"] for s in plan.steps]}, indent=2))
        secrets = Path(plan.secrets_path).read_text(encoding="utf-8")
        if "sk-demo-not-real" not in secrets:
            errors.append("secrets.env missing api key")
        # Secrets must not land in the git checkout.
        if str(ROOT) in plan.work_dir and "tmp" not in plan.work_dir:
            errors.append("work dir resolved inside the repo")

    bgra = render_splash_bgra()
    if len(bgra) != 480 * 480 * 4:
        errors.append(f"splash size {len(bgra)}")

    if hit_test("main", 100, 150) != "vol_down":
        errors.append("vol_down hitbox drifted")
    if hit_test("main", 240, 400) != "back":
        errors.append("back hitbox drifted")
    if set(MAIN_HITS) < {"vol_down", "vol_up", "mute", "persona", "voice", "language", "back"}:
        errors.append("live Settings actions missing")

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for token in ("*.img", "secrets.env", "wpa_supplicant.conf", "amonet-rook/"):
        if token not in gitignore:
            errors.append(f".gitignore missing {token}")

    policy = FirewallPolicy.from_config({"enabled": True, "mode": "dry-run"})
    if not policy.amazon_would_be_blocked():
        errors.append("amazon hosts not blocked by default policy")
    if not policy.grok_would_be_allowed():
        errors.append("xAI/Grok hosts not allowed by default policy")
    plan = "\n".join(FirewallEngine(policy).plan())
    if "inet grok_spot" not in plan:
        errors.append("firewall plan missing isolated table")
    if "8742" not in plan or "8743" not in plan:
        errors.append("firewall plan missing LAN companion ports 8742/8743")
    if "192.168.0.0/16" not in plan:
        errors.append("firewall plan missing RFC1918 LAN allow")
    for port in ("1900", "5353", "6666", "6667", "7000"):
        if f"udp dport {port}" not in plan:
            errors.append(f"firewall plan missing LAN IoT UDP {port}")

    index = static_bytes("index.html")
    if not index or b"NOIC BEACON" not in index[0]:
        errors.append("webui index missing")
    if b"<title>NOIC Beacon</title>" not in (index[0] if index else b""):
        errors.append("webui title must be NOIC Beacon")
    if b"webpack" in (index[0] if index else b""):
        errors.append("webui must stay vanilla JS")
    if b"AMAZON BLOCKED" in (index[0] if index else b""):
        errors.append("webui must not show AMAZON BLOCKED")
    if b"LOCAL ONLY" not in (index[0] if index else b""):
        errors.append("webui missing LOCAL ONLY badge")

    rc_local = (ROOT / "hardware" / "echo-spot" / "rc.local").read_text(encoding="utf-8")
    if "chroot" not in rc_local or "/data/alpine-grok" not in rc_local:
        errors.append("rc.local splash must run via chroot python3")

    pqe = build_provider({})
    if not isinstance(pqe, UnconfiguredProvider):
        errors.append("default PQE provider must be unconfigured")

    helper = ROOT / "os" / "firewall" / "grok-spot-firewall.sh"
    if not helper.is_file():
        errors.append("os/firewall/grok-spot-firewall.sh missing")
    else:
        text = helper.read_text(encoding="utf-8")
        if "--apply" not in text or "dry-run" not in text:
            errors.append("firewall script missing dry-run/--apply")
        if "flush table inet filter" in text:
            errors.append("firewall script must not flush the global filter table")
        for port in ("1900", "5353", "6666", "6667", "7000"):
            if port not in text:
                errors.append(f"firewall script missing LAN IoT UDP {port}")
    iot = ROOT / "os" / "firewall" / "allow-lan-iot-discovery.sh"
    if not iot.is_file():
        errors.append("os/firewall/allow-lan-iot-discovery.sh missing")
    else:
        iot_text = iot.read_text(encoding="utf-8")
        if "192.168.0.0/16" not in iot_text or "xt_multiport" not in iot_text:
            errors.append("LAN IoT helper missing RFC1918 or multiport fallback")
        if "tcp" in iot_text.lower() and "-p tcp" in iot_text:
            errors.append("LAN IoT helper must not open TCP")
        if "INPUT policy is not modified" not in iot_text:
            errors.append("LAN IoT helper must not change INPUT policy")

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if "github.com/oriondevelopment-bit/noic-beacon" not in readme:
        errors.append("README clone URL must point at noic-beacon")
    if "github.com/oriondevelopment-bit/grok-spot" in readme:
        errors.append("README still has grok-spot GitHub URL")
    if "Install-NOIC-Beacon.command" not in readme:
        errors.append("README missing macOS GUI launcher")

    for rel in (
        "installer/gui/index.html",
        "installer/gui/styles.css",
        "installer/gui/app.js",
        "noic-beacon-installer",
        "Install-NOIC-Beacon.command",
        "Install-NOIC-Beacon.bat",
        "install-noic-beacon.sh",
        "docs/INSTALL_KIT.md",
        "docs/VIDEO_SHOT_LIST.md",
    ):
        if not (ROOT / rel).is_file():
            errors.append(f"missing {rel}")
    gui = (ROOT / "installer/gui/index.html").read_text(encoding="utf-8") if (ROOT / "installer/gui/index.html").is_file() else ""
    if "webpack" in gui:
        errors.append("installer GUI must stay vanilla JS")
    if "VN94DQ" not in gui or "https://noicsurvival.com/terms" not in gui:
        errors.append("installer GUI missing VN94DQ / terms")
    if "Mute + Volume Down" not in gui:
        errors.append("installer GUI missing boot-mode hold instructions")

    with tempfile.TemporaryDirectory(prefix="noic-gui-dry-") as tmp:
        engine = InstallerEngine(dry_run=True, work_dir=Path(tmp), repo_root=ROOT)
        engine.set_secrets(wifi_psk="hunter2-wifi-password", api_key="xai-super-secret-key-value")
        clean = sanitize_snapshot(engine.coach_snapshot())
        blob = json.dumps(clean)
        if "hunter2" in blob or "xai-super-secret" in blob:
            errors.append("coach snapshot leaked secrets")
        if engine.snapshot()["buttons_enabled"]["flash"]:
            errors.append("flash must stay disabled until waiver")
        engine.accept_waiver(True, label=WAIVER_LABEL)
        if not engine.snapshot()["buttons_enabled"]["flash"]:
            errors.append("flash should enable after waiver")

    if errors:
        print("DRY-RUN FAILURES:", file=sys.stderr)
        for item in errors:
            print(f" - {item}", file=sys.stderr)
        return 1
    print("dry-run check OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
