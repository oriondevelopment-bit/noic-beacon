"""Pull-based signed OTA: Ed25519, SHA-256, atomic swap, rollback."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from grok_spot.config import DEFAULTS
from grok_spot.ota import (
    DEFAULT_MANIFEST_URL,
    DEFAULT_OTA_PUBLIC_KEY,
    OtaConfig,
    OtaError,
    OtaManager,
    canonical_manifest_bytes,
    compare_versions,
    decode_key_bytes,
    default_http_get,
    generate_ed25519_keypair,
    is_newer,
    ota_from_mapping,
    parse_manifest,
    persist_ota_config,
    sha256_bytes,
    sha256_file,
    sign_ed25519,
    verify_ed25519,
    verify_manifest_signature,
)

REPO = Path(__file__).resolve().parents[1]
SIGN_RELEASE = REPO / "tools" / "sign_release.py"


def _signed_manifest(version: str, tarball_url: str, digest: str, private: bytes) -> dict:
    body = {
        "version": version,
        "released_at": "2026-12-27T00:00:00+00:00",
        "tarball_url": tarball_url,
        "sha256": digest,
        "notes": "test",
    }
    signature = sign_ed25519(private, canonical_manifest_bytes(body))
    body["signature"] = base64.b64encode(signature).decode("ascii")
    return body


def _tarball(
    path: Path,
    version: str = "0.9.0",
    *,
    include_tools: bool = False,
    poison_user_files: bool = False,
) -> Path:
    root = path / f"pkg-{version}"
    pkg = root / "src" / "grok_spot"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\nNEW_CODE = True\n', encoding="utf-8")
    (pkg / "fresh.py").write_text("# added by OTA\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f"[project]\nname = 'grok-spot'\nversion = '{version}'\n", encoding="utf-8"
    )
    if include_tools:
        tools = root / "tools"
        tools.mkdir()
        (tools / "sign_release.py").write_text("# ota tools marker\n", encoding="utf-8")
    if poison_user_files:
        (root / ".env").write_text("XAI_API_KEY=pwned\n", encoding="utf-8")
        (root / "config.yaml").write_text("ota: {public_key: ''}\n", encoding="utf-8")
        (root / "reminders.json").write_text("[]\n", encoding="utf-8")
        (root / "run_spot.py").write_text("# pwned\n", encoding="utf-8")
        (root / "people").mkdir()
        (root / "models").mkdir()
    archive = path / f"release-{version}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(root, arcname=f"noic-beacon-{version}")
    return archive


def _stat_snapshot(path: Path) -> dict:
    st = path.lstat()
    info: dict = {
        "mode": stat.S_IMODE(st.st_mode),
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "is_dir": path.is_dir() and not path.is_symlink(),
        "is_file": path.is_file() and not path.is_symlink(),
    }
    if info["is_file"]:
        info["sha256"] = sha256_file(path)
        info["text"] = path.read_bytes()
    return info


def _tree_snapshot(root: Path, rel: str) -> dict[str, dict]:
    base = root / rel
    snaps: dict[str, dict] = {rel: _stat_snapshot(base)}
    if base.is_dir() and not base.is_symlink():
        for child in sorted(base.rglob("*")):
            snaps[str(child.relative_to(root))] = _stat_snapshot(child)
    return snaps


PROTECTED_RELATIVE = (
    ".env",
    "config.yaml",
    "people",
    "people/alice",
    "people/alice/profile.md",
    "reminders.json",
    "grok-spot.db",
    "models",
    "models/keep.bin",
    "glibc-py",
    "glibc-py/bin",
    "glibc-py/bin/python3",
    "matter-env",
    "matter-env/pyvenv.cfg",
    "matter-data",
    "matter-data/fabric.json",
    "run_spot.py",
    "backup-2026-01-01",
    "backup-2026-01-01/keep.txt",
    "grok-spot.log",
)


def _seed_live_install(install: Path) -> None:
    """Realistic /data/grok-spot layout: user data + runtimes + old src/."""
    (install / "src" / "grok_spot").mkdir(parents=True)
    (install / "src" / "grok_spot" / "__init__.py").write_text(
        '__version__ = "0.4.0"\nOLD_CODE = True\n', encoding="utf-8"
    )
    (install / "src" / "grok_spot" / "legacy.py").write_text("# previous tree\n", encoding="utf-8")
    (install / "tools").mkdir()
    (install / "tools" / "old_tool.py").write_text("# old tools\n", encoding="utf-8")
    (install / "pyproject.toml").write_text("[project]\nname = 'grok-spot'\nversion = '0.4.0'\n", encoding="utf-8")
    (install / ".env").write_text("XAI_API_KEY=secret-live-key\n", encoding="utf-8")
    os.chmod(install / ".env", 0o600)
    (install / "config.yaml").write_text("persona: {preset: snarky}\n", encoding="utf-8")
    os.chmod(install / "config.yaml", 0o600)
    alice = install / "people" / "alice"
    alice.mkdir(parents=True)
    (alice / "profile.md").write_text("# Alice\nlikes tea\n", encoding="utf-8")
    (install / "reminders.json").write_text('{"items": ["pills"]}\n', encoding="utf-8")
    os.chmod(install / "reminders.json", 0o600)
    (install / "grok-spot.db").write_bytes(b"SQLite-fake-bytes")
    os.chmod(install / "grok-spot.db", 0o600)
    (install / "models").mkdir()
    (install / "models" / "keep.bin").write_bytes(b"\x00onnx-model")
    glibc_bin = install / "glibc-py" / "bin"
    glibc_bin.mkdir(parents=True)
    (glibc_bin / "python3").write_text("#!/bin/sh\necho fake\n", encoding="utf-8")
    os.chmod(glibc_bin / "python3", 0o755)
    (install / "matter-env").mkdir()
    (install / "matter-env" / "pyvenv.cfg").write_text("home = /data/grok-spot/glibc-py\n", encoding="utf-8")
    (install / "matter-data").mkdir()
    (install / "matter-data" / "fabric.json").write_text('{"fabric": 1}\n', encoding="utf-8")
    (install / "run_spot.py").write_text("#!/usr/bin/env python3\nprint('live')\n", encoding="utf-8")
    os.chmod(install / "run_spot.py", 0o755)
    backup = install / "backup-2026-01-01"
    backup.mkdir()
    (backup / "keep.txt").write_text("do-not-delete\n", encoding="utf-8")
    (install / "grok-spot.log").write_text("boot ok\n", encoding="utf-8")


def _assert_protected_untouched(install: Path, before: dict[str, dict]) -> None:
    after: dict[str, dict] = {}
    for rel in PROTECTED_RELATIVE:
        after.update(_tree_snapshot(install, rel))
    assert after == before


OFFICIAL_V040_MANIFEST = {
    "version": "0.4.0",
    "released_at": "2026-12-27T23:13:31+00:00",
    "tarball_url": "https://github.com/oriondevelopment-bit/noic-beacon/releases/download/v0.4.0/noic-beacon-0.4.0.tar.gz",
    "sha256": "5b3c261eaa7749b8e1d076ba5357594f912dc13a06e12bc715cc8c1f8b1bbe20",
    "notes": (
        "NOIC Beacon v0.4.0: signed pull-only OTA updates, spoken/screen reminders "
        "with monthly power-cycle reminder, Find My iPhone/iPad, Family Check-In, "
        "Nest Matter Wi-Fi pairing fix."
    ),
    "signature": "lTu35OF11lJXAnEZ5wtcup4ATM4CJ7tj3aAIJlEht7/mFnBrLMdBzmIq1QjjYGNNXlabv9N8PzJWCQaUWamNCA==",
}


def test_version_compare_and_https_manifest_defaults() -> None:
    assert compare_versions("0.4.0", "0.3.0") == 1
    assert is_newer("0.4.1", "0.4.0")
    assert not is_newer("0.4.0", "0.4.0")
    assert "https://" in DEFAULT_MANIFEST_URL
    assert "oriondevelopment-bit/noic-beacon" in DEFAULT_MANIFEST_URL


def test_ed25519_roundtrip_and_reject_bad_signature() -> None:
    private, public = generate_ed25519_keypair()
    message = canonical_manifest_bytes(
        {"version": "1.0.0", "released_at": "", "tarball_url": "https://example.com/a.tgz", "sha256": "a" * 64}
    )
    signature = sign_ed25519(private, message)
    assert verify_ed25519(public, message, signature) is True
    assert verify_ed25519(public, message + b"x", signature) is False
    assert verify_ed25519(public, message, b"\x00" * 64) is False


def test_parse_manifest_requires_https_and_signature() -> None:
    with pytest.raises(OtaError, match="HTTPS"):
        parse_manifest(
            {
                "version": "1.0.0",
                "tarball_url": "http://example.com/a.tgz",
                "sha256": "a" * 64,
                "signature": "aaaa",
            }
        )
    with pytest.raises(OtaError, match="signature"):
        parse_manifest(
            {
                "version": "1.0.0",
                "tarball_url": "https://example.com/a.tgz",
                "sha256": "a" * 64,
            }
        )
    with pytest.raises(OtaError, match="HTTPS"):
        default_http_get("http://example.com/manifest.json")


def test_missing_public_key_fails_closed() -> None:
    with pytest.raises(OtaError, match="public key"):
        decode_key_bytes("")
    private, public = generate_ed25519_keypair()
    manifest = _signed_manifest("9.0.0", "https://example.com/a.tgz", "b" * 64, private)
    with pytest.raises(OtaError, match="public key"):
        verify_manifest_signature(manifest, "")


def test_check_and_apply_atomic_swap_then_confirm(tmp_path: Path) -> None:
    private, public = generate_ed25519_keypair()
    archive = _tarball(tmp_path, "0.9.0")
    digest = sha256_file(archive)
    tarball_url = "https://example.com/releases/noic-beacon-0.9.0.tar.gz"
    manifest_url = "https://example.com/releases/manifest.json"
    manifest = _signed_manifest("0.9.0", tarball_url, digest, private)
    blobs = {
        manifest_url: (200, json.dumps(manifest).encode("utf-8"), "application/json"),
        tarball_url: (200, archive.read_bytes(), "application/gzip"),
    }

    def http_get(url: str):
        if url not in blobs:
            return 404, b"", ""
        return blobs[url]

    install = tmp_path / "live"
    install.mkdir()
    (install / "OLD.txt").write_text("previous", encoding="utf-8")
    (install / "src" / "grok_spot").mkdir(parents=True)
    (install / "src" / "grok_spot" / "__init__.py").write_text('__version__ = "0.4.0"\n', encoding="utf-8")
    state = tmp_path / "ota-state"
    manager = OtaManager(
        OtaConfig(public_key=public.hex(), manifest_url=manifest_url, auto_update=True),
        state_dir=state,
        install_root=install,
        current_version="0.4.0",
        http_get=http_get,
        clock=lambda: datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    checked = manager.check()
    assert checked["ok"] is True
    assert checked["update_available"] is True
    applied = manager.apply()
    assert applied["ok"] is True
    assert applied["pending_verification"] is True
    assert (install / "OLD.txt").read_text(encoding="utf-8") == "previous"
    assert (install / "src" / "grok_spot" / "__init__.py").is_file()
    assert "0.9.0" in (install / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8")
    assert (state / "backup" / "src" / "grok_spot" / "__init__.py").is_file()
    assert "0.4.0" in (state / "backup" / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8")
    assert not (state / "backup" / "OLD.txt").exists()
    assert (state / "pending.json").is_file()
    assert (state / "boot_guard.py").is_file()
    confirmed = manager.on_startup(health_ok=True)
    assert confirmed["healthy"] is True
    assert not (state / "pending.json").exists()
    assert manager.current_version == "0.9.0"


def test_sha256_mismatch_and_bad_signature_never_extract(tmp_path: Path) -> None:
    private, public = generate_ed25519_keypair()
    archive = _tarball(tmp_path)
    tarball_url = "https://example.com/a.tgz"
    manifest_url = "https://example.com/manifest.json"
    bad_hash = _signed_manifest("0.9.0", tarball_url, "ab" * 32, private)
    blobs = {
        manifest_url: (200, json.dumps(bad_hash).encode("utf-8"), "application/json"),
        tarball_url: (200, archive.read_bytes(), "application/gzip"),
    }
    manager = OtaManager(
        OtaConfig(public_key=public.hex(), manifest_url=manifest_url),
        state_dir=tmp_path / "ota",
        install_root=tmp_path / "live",
        current_version="0.4.0",
        http_get=lambda url: blobs.get(url, (404, b"", "")),
    )
    (tmp_path / "live").mkdir()
    (tmp_path / "live" / "keep.txt").write_text("safe", encoding="utf-8")
    applied = manager.apply()
    assert applied["ok"] is False
    assert "SHA-256" in (applied.get("error") or "")
    assert (tmp_path / "live" / "keep.txt").read_text(encoding="utf-8") == "safe"

    other, _ = generate_ed25519_keypair()
    forged = _signed_manifest("0.9.0", tarball_url, sha256_file(archive), other)
    blobs[manifest_url] = (200, json.dumps(forged).encode("utf-8"), "application/json")
    checked = manager.check()
    assert checked["ok"] is False
    assert "signature" in (checked.get("error") or "").lower()


def test_unhealthy_boot_rolls_back(tmp_path: Path) -> None:
    private, public = generate_ed25519_keypair()
    archive = _tarball(tmp_path, "0.9.0")
    tarball_url = "https://example.com/a.tgz"
    manifest_url = "https://example.com/manifest.json"
    manifest = _signed_manifest("0.9.0", tarball_url, sha256_file(archive), private)
    blobs = {
        manifest_url: (200, json.dumps(manifest).encode("utf-8"), "application/json"),
        tarball_url: (200, archive.read_bytes(), "application/gzip"),
    }
    install = tmp_path / "live"
    install.mkdir()
    (install / "OLD.txt").write_text("previous", encoding="utf-8")
    (install / "src" / "grok_spot").mkdir(parents=True)
    (install / "src" / "grok_spot" / "__init__.py").write_text('__version__ = "0.4.0"\n', encoding="utf-8")
    manager = OtaManager(
        OtaConfig(public_key=public.hex(), manifest_url=manifest_url),
        state_dir=tmp_path / "ota",
        install_root=install,
        current_version="0.4.0",
        http_get=lambda url: blobs[url],
    )
    assert manager.apply()["ok"] is True
    assert (install / "OLD.txt").read_text(encoding="utf-8") == "previous"
    assert "0.9.0" in (install / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8")
    rolled = manager.on_startup(health_ok=False)
    assert rolled["rolled_back"] is True
    assert rolled["rolled_back_to"] == "0.4.0"
    assert (install / "OLD.txt").read_text(encoding="utf-8") == "previous"
    assert (install / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8") == '__version__ = "0.4.0"\n'
    assert not (tmp_path / "ota" / "pending.json").exists()
    status = manager.status()
    assert status["rollback"]["rolled_back_to"] == "0.4.0"


def test_ota_api_and_persist_chmod_600(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    manager = OtaManager(
        OtaConfig(public_key="", auto_update=True, check_hour=3),
        state_dir=tmp_path / "ota",
        install_root=tmp_path / "live",
        config_path=config_path,
        current_version="0.4.0",
        http_get=lambda url: (_ for _ in ()).throw(OtaError("OTA downloads must use HTTPS")),
    )
    status = manager.handle_api("GET", "/api/ota/status", {})
    assert status["pull_only"] is True
    assert status["inbound_ports"] is False
    assert status["current_version"] == "0.4.0"
    patched = manager.handle_api("POST", "/api/ota/config", {"auto_update": False, "check_hour": 4})
    assert patched["ok"] is True
    assert patched["auto_update"] is False
    assert patched["check_hour"] == 4
    assert config_path.is_file()
    mode = stat.S_IMODE(config_path.stat().st_mode)
    assert mode == 0o600
    dumped = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert dumped["ota"]["auto_update"] is False
    https_only = persist_ota_config(config_path, {"manifest_url": "https://example.com/manifest.json"})
    assert dumped["ota"]["check_hour"] == 4 or https_only["ota"]["check_hour"] == 4


def test_sign_release_cli_generate_sign_verify(tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    gen = subprocess.run(
        [sys.executable, str(SIGN_RELEASE), "generate-keypair", "--out-dir", str(keys)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    assert "ota-ed25519.pk" in gen.stdout
    sk = keys / "ota-ed25519.sk"
    pk = keys / "ota-ed25519.pk"
    assert stat.S_IMODE(sk.stat().st_mode) == 0o600
    archive = _tarball(tmp_path, "0.9.1")
    manifest = tmp_path / "manifest.json"
    signed = subprocess.run(
        [
            sys.executable,
            str(SIGN_RELEASE),
            "sign",
            "--key",
            str(sk),
            "--tarball",
            str(archive),
            "--version",
            "0.9.1",
            "--tarball-url",
            "https://github.com/oriondevelopment-bit/noic-beacon/releases/download/v0.9.1/noic-beacon-0.9.1.tar.gz",
            "--public-key",
            str(pk),
            "--out",
            str(manifest),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    assert "sha256" in signed.stdout
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["version"] == "0.9.1"
    assert payload["tarball_url"].startswith("https://")
    verified = subprocess.run(
        [
            sys.executable,
            str(SIGN_RELEASE),
            "verify",
            "--manifest",
            str(manifest),
            "--public-key",
            str(pk),
            "--tarball",
            str(archive),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert "signature: OK" in verified.stdout
    assert "sha256: OK" in verified.stdout
    # Public files never include private key material.
    assert "PRIVATE" not in payload["signature"]
    assert len(sha256_bytes(archive.read_bytes())) == 64


def test_default_ota_config_ships_official_ed25519_key() -> None:
    assert OtaConfig().public_key == (
        "hex:38e495d76010ba85f93425fd08973dbf782553afc1b9008dc014aae202497045"
    )
    assert OtaConfig().public_key == DEFAULT_OTA_PUBLIC_KEY
    assert ota_from_mapping({}).public_key == DEFAULT_OTA_PUBLIC_KEY
    assert ota_from_mapping(None).public_key == DEFAULT_OTA_PUBLIC_KEY
    assert DEFAULTS["ota"]["public_key"] == DEFAULT_OTA_PUBLIC_KEY
    key = decode_key_bytes(OtaConfig().public_key)
    assert len(key) == 32
    verify_manifest_signature(OFFICIAL_V040_MANIFEST, OtaConfig().public_key)
    verify_manifest_signature(OFFICIAL_V040_MANIFEST, DEFAULT_OTA_PUBLIC_KEY)
    tampered = dict(OFFICIAL_V040_MANIFEST)
    tampered["sha256"] = "ab" * 32
    with pytest.raises(OtaError, match="signature"):
        verify_manifest_signature(tampered, OtaConfig().public_key)


def test_blank_public_key_still_fails_closed() -> None:
    assert ota_from_mapping({"public_key": ""}).public_key == ""
    assert ota_from_mapping({"public_key": "   "}).public_key == ""
    other, _ = generate_ed25519_keypair()
    manager = OtaManager(OtaConfig(), current_version="0.4.0")
    other_manifest = _signed_manifest("9.0.0", "https://example.com/a.tgz", "b" * 64, other)
    with pytest.raises(OtaError, match="signature"):
        verify_manifest_signature(other_manifest, manager.config.public_key)
    with pytest.raises(OtaError, match="public key"):
        verify_manifest_signature(other_manifest, "")


def test_code_only_swap_preserves_user_data_and_runtimes(tmp_path: Path) -> None:
    private, public = generate_ed25519_keypair()
    archive = _tarball(tmp_path, "0.9.0", include_tools=True, poison_user_files=True)
    tarball_url = "https://example.com/releases/noic-beacon-0.9.0.tar.gz"
    manifest_url = "https://example.com/releases/manifest.json"
    manifest = _signed_manifest("0.9.0", tarball_url, sha256_file(archive), private)
    blobs = {
        manifest_url: (200, json.dumps(manifest).encode("utf-8"), "application/json"),
        tarball_url: (200, archive.read_bytes(), "application/gzip"),
    }
    install = tmp_path / "data" / "grok-spot"
    install.mkdir(parents=True)
    _seed_live_install(install)
    before: dict[str, dict] = {}
    for rel in PROTECTED_RELATIVE:
        before.update(_tree_snapshot(install, rel))

    manager = OtaManager(
        OtaConfig(public_key=public.hex(), manifest_url=manifest_url),
        state_dir=tmp_path / "ota-state",
        install_root=install,
        current_version="0.4.0",
        http_get=lambda url: blobs[url],
        clock=lambda: datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    applied = manager.apply()
    assert applied["ok"] is True
    init_text = (install / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8")
    assert ' __version__ = "0.9.0"' in init_text or '__version__ = "0.9.0"' in init_text
    assert "NEW_CODE = True" in init_text
    assert (install / "src" / "grok_spot" / "fresh.py").is_file()
    assert not (install / "src" / "grok_spot" / "legacy.py").exists()
    assert (install / "tools" / "sign_release.py").read_text(encoding="utf-8") == "# ota tools marker\n"
    assert not (install / "tools" / "old_tool.py").exists()
    assert "0.9.0" in (install / "pyproject.toml").read_text(encoding="utf-8")
    _assert_protected_untouched(install, before)
    backup_src = tmp_path / "ota-state" / "backup" / "src" / "grok_spot" / "__init__.py"
    assert "OLD_CODE = True" in backup_src.read_text(encoding="utf-8")
    assert not (tmp_path / "ota-state" / "backup" / ".env").exists()

    rolled = manager.on_startup(health_ok=False)
    assert rolled["rolled_back"] is True
    restored = (install / "src" / "grok_spot" / "__init__.py").read_text(encoding="utf-8")
    assert "OLD_CODE = True" in restored
    assert '__version__ = "0.4.0"' in restored
    assert (install / "src" / "grok_spot" / "legacy.py").is_file()
    assert not (install / "src" / "grok_spot" / "fresh.py").exists()
    assert (install / "tools" / "old_tool.py").is_file()
    assert not (install / "tools" / "sign_release.py").exists()
    assert "0.4.0" in (install / "pyproject.toml").read_text(encoding="utf-8")
    _assert_protected_untouched(install, before)


def test_default_config_verifies_and_applies_official_key_signed_update(tmp_path: Path) -> None:
    """OtaManager with default OtaConfig uses the baked-in key (no public_key override)."""
    archive = _tarball(tmp_path, "0.9.0")
    tarball_url = "https://example.com/a.tgz"
    manifest_url = "https://example.com/manifest.json"
    # Sign with a throwaway key — default config must reject it.
    other, _ = generate_ed25519_keypair()
    forged = _signed_manifest("0.9.0", tarball_url, sha256_file(archive), other)
    blobs = {
        manifest_url: (200, json.dumps(forged).encode("utf-8"), "application/json"),
        tarball_url: (200, archive.read_bytes(), "application/gzip"),
    }
    install = tmp_path / "live"
    install.mkdir()
    (install / ".env").write_text("keep=me\n", encoding="utf-8")
    manager = OtaManager(
        OtaConfig(manifest_url=manifest_url),
        state_dir=tmp_path / "ota",
        install_root=install,
        current_version="0.4.0",
        http_get=lambda url: blobs[url],
    )
    assert manager.config.public_key == DEFAULT_OTA_PUBLIC_KEY
    checked = manager.check()
    assert checked["ok"] is False
    assert "signature" in (checked.get("error") or "").lower()
    assert (install / ".env").read_text(encoding="utf-8") == "keep=me\n"

    seen: dict[str, bytes] = {}

    def spy(pk: bytes, msg: bytes, sig: bytes) -> bool:
        seen["pk"] = pk
        return verify_ed25519(pk, msg, sig)

    spy_manager = OtaManager(
        OtaConfig(manifest_url=manifest_url),
        state_dir=tmp_path / "ota-spy",
        install_root=install,
        current_version="0.4.0",
        http_get=lambda url: blobs[url],
        verify=spy,
    )
    spy_manager.check()
    assert seen["pk"] == decode_key_bytes(DEFAULT_OTA_PUBLIC_KEY)
