"""Pull-based signed OTA updater for NOIC Beacon.

The Beacon never opens inbound ports for updates. It pulls a signed JSON
manifest over HTTPS, verifies an Ed25519 signature against a pinned public
key, verifies SHA-256 of the tarball, stages the extract, swaps atomically,
and rolls back automatically if the new version does not come up healthy.

No secrets belong in this module. The Ed25519 *public* key may be pinned in
config.yaml; the matching private key stays with maintainers (see
``tools/sign_release.py``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tarfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

from grok_spot import __version__ as PACKAGE_VERSION

logger = logging.getLogger("grok_spot.ota")

DEFAULT_REPO = "oriondevelopment-bit/noic-beacon"
DEFAULT_MANIFEST_URL = (
    f"https://github.com/{DEFAULT_REPO}/releases/latest/download/manifest.json"
)
DEFAULT_CHECK_HOUR = 3
HEALTH_BOOTS_BEFORE_ROLLBACK = 1
PENDING_NAME = "pending.json"
STATE_NAME = "state.json"
BOOT_GUARD_NAME = "boot_guard.py"
STAGE_DIRNAME = "stage"
BACKUP_DIRNAME = "backup"
DOWNLOAD_NAME = "release.tar.gz"

HttpGet = Callable[[str], tuple[int, bytes, str]]
ClockFn = Callable[[], datetime]


class OtaError(RuntimeError):
    """User-visible OTA failure."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def local_now() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


def iso(ts: datetime | None = None) -> str:
    value = ts or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def secure_chmod(path: Path, mode: int = 0o600) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        logger.debug("could not chmod %s %s", oct(mode), path)


def write_json_secure(path: Path, payload: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    secure_chmod(tmp, mode)
    tmp.replace(path)
    secure_chmod(path, mode)


def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Bytes that the Ed25519 signature covers (signature field excluded)."""
    body = {
        "version": str(manifest.get("version") or ""),
        "released_at": str(manifest.get("released_at") or ""),
        "tarball_url": str(manifest.get("tarball_url") or ""),
        "sha256": str(manifest.get("sha256") or "").lower(),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def decode_key_bytes(text: str) -> bytes:
    raw = str(text or "").strip()
    if not raw:
        raise OtaError("OTA public key is not configured")
    if raw.startswith("hex:"):
        raw = raw[4:]
    if raw.startswith("base64:"):
        import base64

        return base64.b64decode(raw[7:])
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in "+/=")
    if all(ch in "0123456789abcdefABCDEF" for ch in cleaned) and len(cleaned) in {64, 128}:
        return bytes.fromhex(cleaned)
    import base64

    return base64.b64decode(cleaned)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compare_versions(left: str, right: str) -> int:
    """Return -1 / 0 / 1 like ``cmp``. Non-numeric suffixes compare as strings."""

    def parts(value: str) -> list[Any]:
        text = str(value or "0").strip().lstrip("vV")
        bits: list[Any] = []
        for token in text.replace("-", ".").split("."):
            if token.isdigit():
                bits.append(int(token))
            else:
                bits.append(token)
        return bits or [0]

    a, b = parts(left), parts(right)
    n = max(len(a), len(b))
    a.extend([0] * (n - len(a)))
    b.extend([0] * (n - len(b)))
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def is_newer(candidate: str, current: str) -> bool:
    return compare_versions(candidate, current) > 0


def verify_ed25519(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify Ed25519. Fails closed if cryptography / PyNaCl are missing."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature

        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except ImportError:
        pass
    except Exception:
        return False
    try:
        import nacl.exceptions
        import nacl.signing

        nacl.signing.VerifyKey(public_key).verify(message, signature)
        return True
    except ImportError:
        logger.warning("neither cryptography nor PyNaCl is installed; cannot verify OTA signatures")
        return False
    except Exception:
        return False


def sign_ed25519(private_key: bytes, message: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        return Ed25519PrivateKey.from_private_bytes(private_key).sign(message)
    except ImportError:
        pass
    try:
        import nacl.signing

        return bytes(nacl.signing.SigningKey(private_key).sign(message).signature)
    except ImportError as exc:
        raise OtaError(
            "Install cryptography (pip install 'grok-spot[ota]') or PyNaCl to sign releases"
        ) from exc


def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        private = Ed25519PrivateKey.generate()
        return (
            private.private_bytes_raw()
            if hasattr(private, "private_bytes_raw")
            else _crypto_private_raw(private),
            private.public_key().public_bytes_raw()
            if hasattr(private.public_key(), "public_bytes_raw")
            else _crypto_public_raw(private.public_key()),
        )
    except ImportError:
        pass
    try:
        import nacl.signing

        signing = nacl.signing.SigningKey.generate()
        return bytes(signing), bytes(signing.verify_key)
    except ImportError as exc:
        raise OtaError(
            "Install cryptography (pip install 'grok-spot[ota]') or PyNaCl to generate OTA keys"
        ) from exc


def _crypto_private_raw(private: Any) -> bytes:
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    return private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())


def _crypto_public_raw(public: Any) -> bytes:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return public.public_bytes(Encoding.Raw, PublicFormat.Raw)


def default_http_get(url: str, *, timeout: float = 30.0) -> tuple[int, bytes, str]:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise OtaError("OTA downloads must use HTTPS")
    try:
        import httpx
    except ImportError as exc:
        raise OtaError("httpx is required to download OTA updates") from exc
    try:
        response = httpx.get(url, timeout=timeout, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001
        raise OtaError(f"could not download {parsed.netloc}{parsed.path}: {exc}") from exc
    content_type = str(response.headers.get("content-type") or "")
    return int(response.status_code), response.content, content_type


def persist_ota_config(path: str | Path, patch: dict[str, Any]) -> dict[str, Any]:
    config_path = Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    section = dict(data.get("ota") or {})
    for key, value in patch.items():
        if value is None:
            continue
        section[key] = value
    data["ota"] = section
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    secure_chmod(config_path, 0o600)
    return data


@dataclass
class OtaConfig:
    enabled: bool = True
    auto_update: bool = True
    check_hour: int = DEFAULT_CHECK_HOUR
    manifest_url: str = DEFAULT_MANIFEST_URL
    public_key: str = ""
    install_root: str = ""
    repo: str = DEFAULT_REPO

    def public_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "auto_update": bool(self.auto_update),
            "check_hour": int(self.check_hour),
            "manifest_url": self.manifest_url or DEFAULT_MANIFEST_URL,
            "public_key_configured": bool(str(self.public_key or "").strip()),
            "repo": self.repo or DEFAULT_REPO,
            "pull_only": True,
            "inbound_ports": False,
        }


def ota_from_mapping(raw: dict[str, Any] | None) -> OtaConfig:
    data = raw if isinstance(raw, dict) else {}
    try:
        hour = int(data.get("check_hour") if data.get("check_hour") not in (None, "") else DEFAULT_CHECK_HOUR)
    except (TypeError, ValueError):
        hour = DEFAULT_CHECK_HOUR
    hour = max(0, min(23, hour))
    return OtaConfig(
        enabled=bool(data.get("enabled", True)),
        auto_update=bool(data.get("auto_update", True)),
        check_hour=hour,
        manifest_url=str(data.get("manifest_url") or DEFAULT_MANIFEST_URL).strip() or DEFAULT_MANIFEST_URL,
        public_key=str(data.get("public_key") or data.get("ed25519_public_key") or "").strip(),
        install_root=str(data.get("install_root") or "").strip(),
        repo=str(data.get("repo") or DEFAULT_REPO).strip() or DEFAULT_REPO,
    )


def default_install_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_state_dir(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "ota"
    return Path.home() / ".local" / "share" / "grok-spot" / "ota"


def parse_manifest(payload: Any) -> dict[str, Any]:
    if isinstance(payload, (bytes, bytearray, str)):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise OtaError("release manifest is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise OtaError("release manifest must be a JSON object")
    version = str(payload.get("version") or "").strip()
    tarball = str(payload.get("tarball_url") or payload.get("url") or "").strip()
    sha256 = str(payload.get("sha256") or payload.get("sha256sum") or "").strip().lower()
    signature = str(payload.get("signature") or payload.get("sig") or "").strip()
    if not version:
        raise OtaError("release manifest is missing version")
    if not tarball:
        raise OtaError("release manifest is missing tarball_url")
    if urlparse(tarball).scheme != "https":
        raise OtaError("tarball_url must be HTTPS")
    if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
        raise OtaError("release manifest sha256 must be a 64-character hex digest")
    if not signature:
        raise OtaError("release manifest is missing Ed25519 signature")
    return {
        "version": version,
        "released_at": str(payload.get("released_at") or ""),
        "tarball_url": tarball,
        "sha256": sha256,
        "signature": signature,
        "notes": str(payload.get("notes") or payload.get("body") or ""),
    }


def verify_manifest_signature(
    manifest: dict[str, Any],
    public_key_text: str,
    *,
    verify: Callable[[bytes, bytes, bytes], bool] | None = None,
) -> None:
    public_key = decode_key_bytes(public_key_text)
    import base64

    try:
        signature = base64.b64decode(str(manifest.get("signature") or ""), validate=False)
    except Exception as exc:  # noqa: BLE001
        raise OtaError("release signature is not valid Base64") from exc
    message = canonical_manifest_bytes(manifest)
    checker = verify or (lambda pk, msg, sig: verify_ed25519(pk, msg, sig))
    if not checker(public_key, message, signature):
        raise OtaError("Ed25519 signature verification failed — refusing this update")


def find_extracted_root(extract_dir: Path) -> Path:
    """Return the directory that actually holds the release (handles GitHub prefix)."""
    if (extract_dir / "src" / "grok_spot").is_dir() or (extract_dir / "grok_spot").is_dir():
        return extract_dir
    children = [p for p in extract_dir.iterdir() if p.is_dir() and p.name != "__MACOSX"]
    if len(children) == 1:
        child = children[0]
        if (child / "src" / "grok_spot").is_dir() or (child / "grok_spot").is_dir() or (child / "pyproject.toml").is_file():
            return child
    return extract_dir


BOOT_GUARD_SOURCE = '''#!/usr/bin/env python3
"""Stdlib-only OTA boot guard. Copied next to OTA state so a broken release can still roll back."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

PENDING = "pending.json"
FAILED = "failed.marker"


def main() -> int:
    state_dir = Path(__file__).resolve().parent
    pending_path = state_dir / PENDING
    if not pending_path.is_file():
        return 0
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(pending, dict):
        return 0
    boots = int(pending.get("boots") or 0)
    backup = Path(str(pending.get("backup") or ""))
    install_root = Path(str(pending.get("install_root") or ""))
    failed = (state_dir / FAILED).is_file()
    if boots < 1 and not failed:
        pending["boots"] = boots + 1
        pending_path.write_text(json.dumps(pending, indent=2) + "\\n", encoding="utf-8")
        return 0
    if not backup.is_dir() or not install_root:
        return 0
    live = install_root
    if live.exists():
        broken = state_dir / "broken"
        if broken.exists():
            shutil.rmtree(broken, ignore_errors=True)
        try:
            live.rename(broken)
        except OSError:
            shutil.rmtree(live, ignore_errors=True)
    try:
        backup.rename(live)
    except OSError:
        shutil.copytree(backup, live, dirs_exist_ok=True)
        shutil.rmtree(backup, ignore_errors=True)
    pending_path.unlink(missing_ok=True)
    (state_dir / FAILED).unlink(missing_ok=True)
    print("ota: rolled back to previous release", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_boot_guard(state_dir: Path) -> Path:
    path = state_dir / BOOT_GUARD_NAME
    state_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(BOOT_GUARD_SOURCE, encoding="utf-8")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


class OtaManager:
    """Pull, verify, stage, swap, and roll back Beacon releases."""

    def __init__(
        self,
        config: OtaConfig | None = None,
        *,
        state_dir: str | Path | None = None,
        install_root: str | Path | None = None,
        config_path: str | Path | None = None,
        current_version: str | None = None,
        http_get: HttpGet | None = None,
        clock: ClockFn | None = None,
        verify: Callable[[bytes, bytes, bytes], bool] | None = None,
        sleep: Callable[[float], None] | None = None,
        on_applied: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.config = config or OtaConfig()
        self.state_dir = Path(state_dir) if state_dir else default_state_dir()
        root = install_root or self.config.install_root or default_install_root()
        self.install_root = Path(root)
        self.config_path = Path(config_path) if config_path else None
        self.current_version = str(current_version or PACKAGE_VERSION)
        self.http_get = http_get or default_http_get
        self.clock = clock or utcnow
        self.verify = verify
        self.sleep = sleep or time.sleep
        self.on_applied = on_applied
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None
        self.last_manifest: dict[str, Any] | None = None
        self.state_dir.mkdir(parents=True, exist_ok=True)

    @property
    def pending_path(self) -> Path:
        return self.state_dir / PENDING_NAME

    @property
    def state_path(self) -> Path:
        return self.state_dir / STATE_NAME

    def _load_state(self) -> dict[str, Any]:
        data = read_json(self.state_path)
        data.setdefault("current_version", self.current_version)
        data.setdefault("last_check", None)
        data.setdefault("last_result", None)
        data.setdefault("rollback", None)
        return data

    def _save_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        data = self._load_state()
        data.update(patch)
        write_json_secure(self.state_path, data)
        return data

    def pending(self) -> dict[str, Any] | None:
        data = read_json(self.pending_path)
        return data or None

    def status(self) -> dict[str, Any]:
        state = self._load_state()
        pending = self.pending()
        available = None
        if self.last_manifest and is_newer(str(self.last_manifest.get("version") or ""), self.current_version):
            available = {
                "version": self.last_manifest.get("version"),
                "released_at": self.last_manifest.get("released_at"),
                "notes": self.last_manifest.get("notes") or "",
            }
        elif isinstance(state.get("available"), dict):
            cand = state["available"]
            if is_newer(str(cand.get("version") or ""), self.current_version):
                available = cand
        rollback = state.get("rollback") if isinstance(state.get("rollback"), dict) else None
        return {
            "ok": True,
            "current_version": self.current_version,
            "enabled": bool(self.config.enabled),
            "auto_update": bool(self.config.auto_update),
            "check_hour": int(self.config.check_hour),
            "last_check": state.get("last_check"),
            "last_result": state.get("last_result"),
            "available": available,
            "pending": pending,
            "rollback": rollback,
            "last_error": self.last_error,
            "pull_only": True,
            "inbound_ports": False,
            "public_key_configured": bool(str(self.config.public_key or "").strip()),
            "manifest_url": self.config.manifest_url,
            **self.config.public_dict(),
        }

    def apply_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "enabled" in patch:
            self.config.enabled = bool(patch["enabled"])
        if "auto_update" in patch:
            self.config.auto_update = bool(patch["auto_update"])
        if "check_hour" in patch and patch["check_hour"] not in (None, ""):
            try:
                self.config.check_hour = max(0, min(23, int(patch["check_hour"])))
            except (TypeError, ValueError):
                return {"ok": False, "error": "check_hour must be 0–23"}
        if "manifest_url" in patch and patch["manifest_url"]:
            url = str(patch["manifest_url"]).strip()
            if urlparse(url).scheme != "https":
                return {"ok": False, "error": "manifest_url must be HTTPS"}
            self.config.manifest_url = url
        if "public_key" in patch:
            self.config.public_key = str(patch.get("public_key") or "").strip()
        if self.config_path is not None:
            persist_ota_config(
                self.config_path,
                {
                    "enabled": self.config.enabled,
                    "auto_update": self.config.auto_update,
                    "check_hour": self.config.check_hour,
                    "manifest_url": self.config.manifest_url,
                    "public_key": self.config.public_key,
                },
            )
        return {"ok": True, **self.status()}

    def check(self, *, apply_if_newer: bool = False) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": True, "skipped": True, "reason": "OTA is turned off", **self.status()}
        try:
            manifest = self.fetch_manifest()
            verify_manifest_signature(manifest, self.config.public_key, verify=self.verify)
        except OtaError as exc:
            self.last_error = str(exc)
            self._save_state({"last_check": iso(self.clock()), "last_result": "error", "last_error": str(exc)})
            return {**self.status(), "ok": False, "error": str(exc)}
        self.last_manifest = manifest
        self.last_error = None
        newer = is_newer(manifest["version"], self.current_version)
        available = {
            "version": manifest["version"],
            "released_at": manifest.get("released_at") or "",
            "notes": manifest.get("notes") or "",
        }
        self._save_state(
            {
                "last_check": iso(self.clock()),
                "last_result": "update_available" if newer else "up_to_date",
                "available": available if newer else None,
                "last_error": None,
            }
        )
        result: dict[str, Any] = {
            "ok": True,
            "update_available": newer,
            "manifest": {k: manifest[k] for k in ("version", "released_at", "tarball_url", "notes") if k in manifest},
            **self.status(),
        }
        if newer and apply_if_newer and self.config.auto_update:
            applied = self.apply(manifest)
            result["applied"] = applied
            result["ok"] = bool(applied.get("ok"))
            if not applied.get("ok"):
                result["error"] = applied.get("error")
        return result

    def fetch_manifest(self) -> dict[str, Any]:
        url = self.config.manifest_url or DEFAULT_MANIFEST_URL
        status, body, _content_type = self.http_get(url)
        if status == 404 and "github.com" in url and "/releases/latest/download/" in url:
            api = f"https://api.github.com/repos/{self.config.repo or DEFAULT_REPO}/releases/latest"
            status, body, _content_type = self.http_get(api)
            if status >= 400:
                raise OtaError(f"could not fetch release manifest (HTTP {status})")
            try:
                release = json.loads(body)
            except json.JSONDecodeError as exc:
                raise OtaError("GitHub release listing is not valid JSON") from exc
            assets = release.get("assets") if isinstance(release, dict) else None
            manifest_url = None
            if isinstance(assets, list):
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    name = str(asset.get("name") or "")
                    if name in {"manifest.json", "ota-manifest.json"}:
                        manifest_url = asset.get("browser_download_url")
                        break
            if not manifest_url:
                raise OtaError("no signed manifest.json on the latest GitHub release")
            status, body, _content_type = self.http_get(str(manifest_url))
        if status >= 400:
            raise OtaError(f"could not fetch release manifest (HTTP {status})")
        return parse_manifest(body)

    def apply(self, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "error": "OTA is turned off"}
        with self._lock:
            try:
                return self._apply_locked(manifest)
            except OtaError as exc:
                self.last_error = str(exc)
                logger.warning("OTA apply failed: %s", exc)
                return {**self.status(), "ok": False, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                logger.exception("OTA apply crashed")
                return {**self.status(), "ok": False, "error": str(exc)}

    def _apply_locked(self, manifest: dict[str, Any] | None) -> dict[str, Any]:
        if manifest is None:
            manifest = self.fetch_manifest()
        else:
            manifest = parse_manifest(manifest) if "signature" in (manifest or {}) else manifest
        verify_manifest_signature(manifest, self.config.public_key, verify=self.verify)
        if not is_newer(str(manifest.get("version") or ""), self.current_version):
            return {"ok": True, "skipped": True, "reason": "already on this version", **self.status()}
        tarball_url = str(manifest["tarball_url"])
        if urlparse(tarball_url).scheme != "https":
            raise OtaError("tarball_url must be HTTPS")
        stage = self.state_dir / STAGE_DIRNAME
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        archive = stage / DOWNLOAD_NAME
        status, body, _content_type = self.http_get(tarball_url)
        if status >= 400:
            raise OtaError(f"could not download release tarball (HTTP {status})")
        archive.write_bytes(body)
        digest = sha256_file(archive)
        expected = str(manifest["sha256"]).lower()
        if digest != expected:
            archive.unlink(missing_ok=True)
            raise OtaError("SHA-256 of the downloaded tarball does not match the signed manifest")
        extract_dir = stage / "extract"
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(archive, "r:*") as tar:
                _safe_extract(tar, extract_dir)
        except (tarfile.TarError, OSError) as exc:
            raise OtaError(f"could not extract release tarball: {exc}") from exc
        source = find_extracted_root(extract_dir)
        backup = self.state_dir / BACKUP_DIRNAME
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        install_root = self.install_root
        install_root.parent.mkdir(parents=True, exist_ok=True)
        if install_root.exists():
            install_root.rename(backup)
        try:
            shutil.copytree(source, install_root)
        except Exception:
            if backup.exists() and not install_root.exists():
                backup.rename(install_root)
            raise
        write_boot_guard(self.state_dir)
        pending = {
            "version": manifest["version"],
            "previous_version": self.current_version,
            "backup": str(backup),
            "install_root": str(install_root),
            "swapped_at": iso(self.clock()),
            "boots": 0,
            "healthy": False,
        }
        write_json_secure(self.pending_path, pending)
        self._save_state(
            {
                "last_result": "applied_pending_verify",
                "available": None,
                "pending_version": manifest["version"],
            }
        )
        payload = {
            "ok": True,
            "applied": True,
            "version": manifest["version"],
            "previous_version": self.current_version,
            "pending_verification": True,
            "message": (
                f"Installed {manifest['version']}. The Beacon will confirm it is healthy on the next start "
                "and automatically roll back if it is not."
            ),
            **self.status(),
        }
        if self.on_applied:
            try:
                self.on_applied(payload)
            except Exception:
                logger.debug("on_applied callback failed", exc_info=True)
        return payload

    def confirm_healthy(self) -> dict[str, Any]:
        pending = self.pending()
        if not pending:
            return {"ok": True, "pending": False}
        pending["healthy"] = True
        pending["confirmed_at"] = iso(self.clock())
        self.pending_path.unlink(missing_ok=True)
        failed = self.state_dir / "failed.marker"
        failed.unlink(missing_ok=True)
        self.current_version = str(pending.get("version") or self.current_version)
        self._save_state(
            {
                "current_version": self.current_version,
                "last_result": "healthy",
                "rollback": None,
                "pending_version": None,
            }
        )
        return {"ok": True, "pending": False, "version": self.current_version, "healthy": True}

    def rollback(self, *, reason: str = "new version failed health check") -> dict[str, Any]:
        pending = self.pending() or {}
        backup = Path(str(pending.get("backup") or (self.state_dir / BACKUP_DIRNAME)))
        if not backup.is_dir():
            return {"ok": False, "error": "no backup is available to roll back to"}
        live = self.install_root
        broken = self.state_dir / "broken"
        if broken.exists():
            shutil.rmtree(broken, ignore_errors=True)
        if live.exists():
            try:
                live.rename(broken)
            except OSError:
                shutil.rmtree(live, ignore_errors=True)
        try:
            backup.rename(live)
        except OSError:
            shutil.copytree(backup, live, dirs_exist_ok=True)
            shutil.rmtree(backup, ignore_errors=True)
        previous = str(pending.get("previous_version") or self.current_version)
        self.current_version = previous
        self.pending_path.unlink(missing_ok=True)
        (self.state_dir / "failed.marker").unlink(missing_ok=True)
        info = {
            "rolled_back_to": previous,
            "failed_version": pending.get("version"),
            "reason": reason,
            "at": iso(self.clock()),
        }
        self._save_state({"last_result": "rolled_back", "rollback": info, "pending_version": None})
        logger.warning("OTA rolled back to %s (%s)", previous, reason)
        return {**self.status(), "ok": True, "rolled_back": True, **info}

    def on_startup(self, *, health_ok: bool = True) -> dict[str, Any]:
        """Call once at process start. Rolls back a pending release that is not healthy."""
        pending = self.pending()
        if not pending:
            return {"ok": True, "pending": False, "action": "none"}
        boots = int(pending.get("boots") or 0) + 1
        pending["boots"] = boots
        write_json_secure(self.pending_path, pending)
        if not health_ok or boots > HEALTH_BOOTS_BEFORE_ROLLBACK:
            return self.rollback(reason="new version failed to come up healthy")
        confirmed = self.confirm_healthy()
        confirmed["action"] = "confirmed"
        return confirmed

    def next_daily_check(self, now: datetime | None = None) -> datetime:
        current = now or local_now()
        if current.tzinfo is None:
            current = current.astimezone()
        target = current.replace(hour=int(self.config.check_hour), minute=0, second=0, microsecond=0)
        if current >= target:
            target = target + timedelta(days=1)
        return target

    def start_daily_scheduler(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._daily_loop, name="grok-spot-ota", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def _daily_loop(self) -> None:
        while not self._stop.is_set():
            try:
                delay = max(5.0, (self.next_daily_check() - local_now()).total_seconds())
            except Exception:
                delay = 3600.0
            if self._stop.wait(min(delay, 3600.0)):
                return
            if self._stop.is_set():
                return
            now = local_now()
            if now.hour != int(self.config.check_hour):
                continue
            try:
                self.check(apply_if_newer=bool(self.config.auto_update))
            except Exception:
                logger.debug("daily OTA check failed", exc_info=True)
            # Avoid a tight loop during the check hour.
            self._stop.wait(3600.0)

    def handle_api(self, method: str, route: str, body: dict[str, Any]) -> dict[str, Any]:
        path = route.rstrip("/") or "/"
        if path in {"/api/ota", "/api/ota/status"} and method in {"GET", "HEAD"}:
            return self.status()
        if path == "/api/ota/check" and method == "POST":
            return self.check(apply_if_newer=bool(body.get("apply") or body.get("apply_if_newer")))
        if path == "/api/ota/apply" and method == "POST":
            return self.apply(body.get("manifest") if isinstance(body.get("manifest"), dict) else None)
        if path == "/api/ota/config":
            if method in {"GET", "HEAD"}:
                return {"ok": True, **self.config.public_dict(), **self.status()}
            if method == "POST":
                return self.apply_config(body)
        if path == "/api/ota/rollback" and method == "POST":
            return self.rollback(reason=str(body.get("reason") or "manual rollback"))
        return {"ok": False, "error": f"unknown OTA route {route}"}


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    dest = dest.resolve()
    for member in tar.getmembers():
        name = member.name.replace("\\", "/")
        if name.startswith("/") or name.startswith("..") or "/../" in f"/{name}/":
            raise OtaError("refusing to extract a tarball with unsafe paths")
        target = (dest / name).resolve()
        try:
            target.relative_to(dest)
        except ValueError as exc:
            raise OtaError("refusing to extract a tarball with unsafe paths") from exc
    tar.extractall(dest, filter="data") if _tar_supports_filter() else tar.extractall(dest)


def _tar_supports_filter() -> bool:
    try:
        return "filter" in tarfile.TarFile.extractall.__code__.co_varnames  # type: ignore[attr-defined]
    except Exception:
        return False
