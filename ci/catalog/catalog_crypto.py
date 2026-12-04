#!/usr/bin/env python3
"""
Canonical JSON + ML-DSA-65 signing for BINARIES_CATALOG.json.

Signed message = UTF-8 bytes of:
  json.dumps(catalog_without_signature, sort_keys=True, separators=(',', ':'), ensure_ascii=True)

The signing key is an ML-DSA-65 PKCS#8 PEM, unencrypted (see ai/docs/signing/key.md).
CI should set KRATE_MANIFEST_KEY_BINARIES.
Zen verifies with zenfw::crypto::verify_catalog_signature_b64 (signing_purpose::binaries / embedded binaries_catalog).

Requires OpenSSL >= 3.5 in PATH (pkeyutl -sign -rawin).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def openssl_bin() -> str:
    return os.environ.get("OPENSSL_BIN") or shutil.which("openssl") or "openssl"


def normalize_pem_secret(pem: str, *, kind: str) -> str:
    """
    Repair a PEM coming from a GitHub Secret / env: BOM, surrounding quotes,
    literal \\n, CRLF. kind ('private'|'public') is only for error messages.
    """
    if pem is None or not str(pem).strip():
        raise ValueError(f"PEM is empty ({kind})")
    s = str(pem).strip().lstrip("\ufeff")
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    if "\\n" in s:
        s = s.replace("\\r\\n", "\n").replace("\\n", "\n")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if "-----BEGIN" not in s or "-----END" not in s:
        raise ValueError(f"PEM ({kind}) is missing BEGIN/END markers — paste the full key, multiline")
    if not s.endswith("\n"):
        s += "\n"
    return s


def prepare_signing_key_pem(private_key_pem: str) -> str:
    """Return unencrypted PKCS#8 PEM suitable for openssl pkeyutl -sign (ML-DSA)."""
    pem = normalize_pem_secret(private_key_pem, kind="private")
    if "BEGIN PUBLIC KEY" in pem:
        raise ValueError("A public key was provided where a private key is required")
    if "ENCRYPTED" in pem:
        raise ValueError("Encrypted private keys are not supported; use unencrypted PKCS#8")

    with tempfile.TemporaryDirectory(prefix="me-cat-keyprep-") as td:
        base = Path(td)
        raw_path = base / "raw.pem"
        raw_path.write_text(pem, encoding="utf-8", newline="\n")
        os.chmod(raw_path, 0o600)

        r = subprocess.run(
            [openssl_bin(), "pkey", "-in", str(raw_path), "-noout", "-text"],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            header = pem.split("\n", 1)[0]
            raise RuntimeError(
                "Invalid signing private key PEM. Expected unencrypted ML-DSA-65 PKCS#8 "
                f"(-----BEGIN PRIVATE KEY-----). Got: {header}\n{(r.stderr or r.stdout or '').strip()}"
            )
        blob = (r.stdout or "") + (r.stderr or "")
        if "ML-DSA" not in blob and "ml-dsa" not in blob.lower():
            raise RuntimeError(
                "Signing key is not ML-DSA (OpenSSL >= 3.5 required). "
                "See ai/docs/signing/key.md"
            )
        return pem


def canonical_catalog_json(catalog: dict[str, object]) -> str:
    """Must stay aligned with zenfw::catalog_canonical_utf8 (sorted keys at every object)."""
    return json.dumps(catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sign_mldsa_openssl(private_key_pem: str, message_utf8: bytes) -> str:
    """Return base64-encoded ML-DSA-65 detached signature."""
    pem = prepare_signing_key_pem(private_key_pem)
    with tempfile.TemporaryDirectory(prefix="me-cat-sign-") as td:
        base = Path(td)
        key_path = base / "key.pem"
        msg_path = base / "msg.bin"
        sig_path = base / "sig.bin"
        with key_path.open("w", encoding="utf-8", newline="\n") as kf:
            kf.write(pem)
        os.chmod(key_path, 0o600)
        msg_path.write_bytes(message_utf8)

        r = subprocess.run(
            [
                openssl_bin(),
                "pkeyutl",
                "-sign",
                "-inkey",
                str(key_path),
                "-rawin",
                "-in",
                str(msg_path),
                "-out",
                str(sig_path),
            ],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()
            raise RuntimeError(
                "openssl pkeyutl -sign failed. Expected ML-DSA-65 PEM + OpenSSL >= 3.5 "
                "(see ai/docs/signing/key.md). " + err
            )
        return base64.b64encode(sig_path.read_bytes()).decode("ascii")


# Back-compat alias used by older call sites / scripts.
def sign_sha256_openssl(private_key_pem: str, message_utf8: bytes) -> str:
    return sign_mldsa_openssl(private_key_pem, message_utf8)


def attach_signature(catalog: dict[str, object], private_key_pem: str) -> None:
    """Mutates catalog: adds base64 signature over the JSON without the signature field."""
    if "signature" in catalog:
        raise ValueError("catalog must not contain signature before signing")
    canon = canonical_catalog_json(catalog).encode("utf-8")
    catalog["signature"] = sign_mldsa_openssl(private_key_pem, canon)


def verify_catalog_file(catalog_path: Path, public_key_pem: str) -> bool:
    """Verify with `openssl pkeyutl -verify -rawin` (matches zenfw)."""
    obj = json.loads(catalog_path.read_text(encoding="utf-8"))
    sig_b64 = obj.pop("signature", None)
    if not isinstance(sig_b64, str) or not sig_b64:
        print("No signature field", file=sys.stderr)
        return False
    canon = canonical_catalog_json(obj).encode("utf-8")
    sig_raw = base64.b64decode(sig_b64, validate=True)
    with tempfile.TemporaryDirectory(prefix="me-cat-vfy-") as td:
        base = Path(td)
        pub_path = base / "pub.pem"
        msg_path = base / "msg.bin"
        sig_path = base / "sig.bin"
        with pub_path.open("w", encoding="utf-8", newline="\n") as pf:
            pf.write(normalize_pem_secret(public_key_pem, kind="public"))
        msg_path.write_bytes(canon)
        sig_path.write_bytes(sig_raw)
        r = subprocess.run(
            [
                openssl_bin(),
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(pub_path),
                "-rawin",
                "-in",
                str(msg_path),
                "-sigfile",
                str(sig_path),
            ],
            capture_output=True,
            text=True,
        )
    if r.returncode != 0:
        print(r.stdout or "", r.stderr or "", file=sys.stderr)
        return False
    return True


def main() -> int:
    p = argparse.ArgumentParser(description="Verify BINARIES_CATALOG.json signature (offline check).")
    p.add_argument("catalog", type=Path)
    p.add_argument("--public-key", type=Path, required=True)
    args = p.parse_args()
    pem = args.public_key.read_text(encoding="utf-8")
    if verify_catalog_file(args.catalog, pem):
        print("OK")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
