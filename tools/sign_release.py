#!/usr/bin/env python3
"""Sign NOIC Beacon OTA release manifests (Ed25519).

The Beacon pulls a signed JSON manifest over HTTPS and verifies it against a
pinned public key before unpacking anything. This helper is for maintainers.

Examples:

    python3 tools/sign_release.py generate-keypair --out-dir ./ota-keys
    python3 tools/sign_release.py sign \\
        --key ./ota-keys/ota-ed25519.sk \\
        --tarball dist/noic-beacon-0.4.1.tar.gz \\
        --version 0.4.1 \\
        --tarball-url https://github.com/oriondevelopment-bit/noic-beacon/releases/download/v0.4.1/noic-beacon-0.4.1.tar.gz \\
        --out dist/manifest.json

Never commit the private key. The public key may be pinned in config.yaml as
``ota.public_key``.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Allow `python3 tools/sign_release.py` from a checkout without installing.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from grok_spot.ota import (  # noqa: E402
    canonical_manifest_bytes,
    generate_ed25519_keypair,
    sha256_file,
    sign_ed25519,
    verify_ed25519,
)


def _read_key(path: Path) -> bytes:
    raw_bytes = path.read_bytes()
    if len(raw_bytes) in {32, 64} and b"\n" not in raw_bytes:
        return raw_bytes[:32]
    hex_line = ""
    b64_line = ""
    for line in raw_bytes.decode("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("hex:"):
            hex_line = line[4:].strip()
        elif line.startswith("base64:"):
            b64_line = line[7:].strip()
        elif not hex_line and not b64_line:
            hex_line = line
    if hex_line:
        cleaned = "".join(ch for ch in hex_line if ch in "0123456789abcdefABCDEF")
        if len(cleaned) in {64, 128}:
            return bytes.fromhex(cleaned[:64])
    if b64_line:
        return base64.b64decode(b64_line)
    text = raw_bytes.decode("utf-8").strip()
    cleaned = "".join(ch for ch in text if ch.isalnum() or ch in "+/=")
    if all(ch in "0123456789abcdefABCDEF" for ch in cleaned) and len(cleaned) in {64, 128}:
        return bytes.fromhex(cleaned[:64])
    return base64.b64decode(cleaned)


def _write_key(path: Path, raw: bytes, *, header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{header}\nhex:{raw.hex()}\nbase64:{base64.b64encode(raw).decode('ascii')}\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def cmd_generate(args: argparse.Namespace) -> int:
    private, public = generate_ed25519_keypair()
    out = Path(args.out_dir)
    sk = out / "ota-ed25519.sk"
    pk = out / "ota-ed25519.pk"
    _write_key(sk, private, header="# NOIC Beacon OTA Ed25519 PRIVATE key. Do not commit.")
    _write_key(pk, public, header="# NOIC Beacon OTA Ed25519 PUBLIC key. Safe to pin in config.yaml.")
    print(f"wrote {sk}")
    print(f"wrote {pk}")
    print(f"public_key hex: {public.hex()}")
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    tarball = Path(args.tarball)
    if not tarball.is_file():
        print(f"tarball not found: {tarball}", file=sys.stderr)
        return 2
    private = _read_key(Path(args.key))
    digest = sha256_file(tarball)
    released = args.released_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    manifest = {
        "version": str(args.version).lstrip("v"),
        "released_at": released,
        "tarball_url": str(args.tarball_url),
        "sha256": digest,
        "notes": args.notes or "",
    }
    signature = sign_ed25519(private, canonical_manifest_bytes(manifest))
    manifest["signature"] = base64.b64encode(signature).decode("ascii")
    if args.public_key:
        public = _read_key(Path(args.public_key))
        if not verify_ed25519(public, canonical_manifest_bytes(manifest), signature):
            print("signed manifest failed self-check against --public-key", file=sys.stderr)
            return 3
    dest = Path(args.out) if args.out else Path("manifest.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {dest}")
    print(f"sha256 {digest}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    public = _read_key(Path(args.public_key))
    signature = base64.b64decode(str(manifest.get("signature") or ""))
    if not verify_ed25519(public, canonical_manifest_bytes(manifest), signature):
        print("signature: FAIL", file=sys.stderr)
        return 1
    print("signature: OK")
    if args.tarball:
        digest = sha256_file(Path(args.tarball))
        expected = str(manifest.get("sha256") or "").lower()
        if digest != expected:
            print(f"sha256: FAIL ({digest} != {expected})", file=sys.stderr)
            return 1
        print("sha256: OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sign NOIC Beacon OTA release manifests (Ed25519)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    gen = sub.add_parser("generate-keypair", help="Write a new Ed25519 keypair")
    gen.add_argument("--out-dir", default="ota-keys")
    gen.set_defaults(func=cmd_generate)

    sign = sub.add_parser("sign", help="Hash a tarball and sign a release manifest")
    sign.add_argument("--key", required=True, help="Private key file from generate-keypair")
    sign.add_argument("--tarball", required=True)
    sign.add_argument("--version", required=True)
    sign.add_argument("--tarball-url", required=True, help="HTTPS URL where the tarball will be published")
    sign.add_argument("--released-at", default="")
    sign.add_argument("--notes", default="")
    sign.add_argument("--public-key", default="", help="Optional public key for a self-check")
    sign.add_argument("--out", default="manifest.json")
    sign.set_defaults(func=cmd_sign)

    verify = sub.add_parser("verify", help="Verify a signed manifest (and optional tarball hash)")
    verify.add_argument("--manifest", required=True)
    verify.add_argument("--public-key", required=True)
    verify.add_argument("--tarball", default="")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
