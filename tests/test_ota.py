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

from grok_spot.ota import (
    DEFAULT_MANIFEST_URL,
    OtaConfig,
    OtaError,
    OtaManager,
    canonical_manifest_bytes,
    compare_versions,
    decode_key_bytes,
    default_http_get,
    generate_ed25519_keypair,
    is_newer,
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


def _tarball(path: Path, version: str = "0.9.0") -> Path:
    root = path / "pkg"
    pkg = root / "src" / "grok_spot"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'grok-spot'\n", encoding="utf-8")
    archive = path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(root, arcname=f"noic-beacon-{version}")
    return archive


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
    assert not (install / "OLD.txt").exists()
    assert (install / "src" / "grok_spot" / "__init__.py").is_file()
    assert (state / "backup" / "OLD.txt").is_file()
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
    manager = OtaManager(
        OtaConfig(public_key=public.hex(), manifest_url=manifest_url),
        state_dir=tmp_path / "ota",
        install_root=install,
        current_version="0.4.0",
        http_get=lambda url: blobs[url],
    )
    assert manager.apply()["ok"] is True
    rolled = manager.on_startup(health_ok=False)
    assert rolled["rolled_back"] is True
    assert rolled["rolled_back_to"] == "0.4.0"
    assert (install / "OLD.txt").read_text(encoding="utf-8") == "previous"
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
