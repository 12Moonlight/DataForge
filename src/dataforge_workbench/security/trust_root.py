"""Offline verification. Keep the pinned manifest and public key outside the bundle."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from .paths import (
    _normalize_darwin_root_alias,
    destination_key,
    external_relative_path,
    open_artifact_file,
    regular_artifact_mode,
    reject_link_ancestors,
)
from .supply_chain import SecurityFinding

ROLES = frozenset(
    ("model", "adapter", "sidecar", "rubric", "dataset", "config", "evidence")
)
VERSION = "v1"
SCHEMA = "dataforge.trust_root.v1"


def _name(name):
    if not isinstance(name, str) or external_relative_path(name).as_posix() != name:
        raise ValueError("Noncanonical bundle path")
    return name


def _inventory(root):
    reject_link_ancestors(root)
    files = set()
    seen = set()
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            name = _name(path.relative_to(root).as_posix())
            key = destination_key(name)
            if key in seen:
                raise ValueError("Ambiguous bundle path")
            seen.add(key)
            info = path.lstat()
            if stat.S_ISDIR(regular_artifact_mode(info)):
                pending.append(path)
            elif info.st_nlink != 1:
                raise ValueError("Hardlinked artifact")
            else:
                files.add(name)
    return files


def _measure(path):
    with open_artifact_file(path) as stream:
        before = os.fstat(stream.fileno())
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        if (
            before.st_nlink != 1
            or after.st_nlink != 1
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or not os.path.samestat(after, path.lstat())
        ):
            raise ValueError("Unstable artifact")
        return {"sha256": digest, "size_bytes": after.st_size}


def _role_matches(name, role):
    filename = Path(name).name.lower()
    if filename.endswith((".safetensors", ".gguf")):
        return role == ("adapter" if "adapter" in filename else "model")
    if filename in {"config.json", "adapter_config.json"}:
        return role == "config"
    return isinstance(role, str) and role in ROLES


def build_trust_manifest(
    bundle_dir, roles, *, trust_root_version=VERSION, signing_key_id=None
):
    """Pin the exact inventory using an explicit relative path -> role map."""
    root = _normalize_darwin_root_alias(Path(bundle_dir).absolute())
    if trust_root_version != VERSION or not roles or set(roles) != _inventory(root):
        raise ValueError("Unknown version or incomplete role map")
    files = []
    for name, role in sorted(roles.items()):
        if not _role_matches(name, role):
            raise ValueError("Invalid artifact role")
        files.append({"relative_path": name, "role": role, **_measure(root / name)})
    if signing_key_id is not None and (
        not isinstance(signing_key_id, str) or not signing_key_id.strip()
    ):
        raise ValueError("Invalid signing key ID")
    return {
        "schema": SCHEMA,
        "trust_root_version": trust_root_version,
        "signing_key_id": signing_key_id,
        "files": files,
    }


def verify_minisign_signature(payload: bytes, signature: str, public_key: str) -> bool:
    """Verify detached minisign text against independently pinned public key text."""
    try:
        with tempfile.TemporaryDirectory() as directory:
            message = Path(directory) / "manifest"
            message.write_bytes(payload)
            sig = message.with_suffix(".minisig")
            sig.write_text(signature, encoding="utf-8")
            return (
                subprocess.run(
                    [
                        "minisign",
                        "-V",
                        "-m",
                        str(message),
                        "-x",
                        str(sig),
                        "-P",
                        public_key,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                ).returncode
                == 0
            )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def verify_bundle(
    bundle_dir,
    manifest,
    *,
    expected_roles=None,
    strict=True,
    revoked_key_ids=None,
    revocation_checked_at=None,
    signature=None,
    public_key=None,
    signature_verifier=None,
):
    """Verify a trusted mapping. Sign compact, key-sorted UTF-8 JSON without a newline.

    A verifier callback takes (canonical_bytes, detached_signature, pinned_public_key).
    Revocation time describes the caller's offline snapshot, never the system clock.
    """
    findings = []
    checked = []
    version = manifest.get("trust_root_version") if isinstance(manifest, dict) else None
    report = {
        "schema": "dataforge.trust_root.verify.v1",
        "verified": False,
        "trust_root_version": version,
        "findings": findings,
        "checked_files": checked,
        "revocation_checked": False,
        "revocation_checked_at": None,
        "signature_verified": False,
        "revocation_checked_online": False,
    }

    def fail(code, name=""):
        findings.append(
            SecurityFinding("HIGH", code, name, code.replace("_", " ")).to_dict()
        )

    if version != VERSION:
        fail("unknown_trust_root_version")
        return report
    files = manifest.get("files")
    if manifest.get("schema") != SCHEMA or not isinstance(files, list) or not files:
        fail("invalid_manifest")
        return report
    key = manifest.get("signing_key_id")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        fail("invalid_key_id")
        return report
    if revoked_key_ids is not None:
        if (
            not isinstance(revoked_key_ids, (list, tuple, set, frozenset))
            or not all(isinstance(k, str) and k.strip() for k in revoked_key_ids)
            or not key
            or (
                revocation_checked_at is not None
                and not isinstance(revocation_checked_at, str)
            )
        ):
            fail("invalid_revocation_check")
        else:
            report.update(
                revocation_checked=True, revocation_checked_at=revocation_checked_at
            )
            if key in revoked_key_ids:
                fail("revoked_key")
    if (
        any(arg is not None for arg in (signature, public_key, signature_verifier))
        or "signature" in manifest
    ):
        verifier = signature_verifier or verify_minisign_signature
        try:
            payload = json.dumps(
                manifest, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
            report["signature_verified"] = bool(
                signature
                and public_key
                and verifier(payload, signature, public_key) is True
            )
        except Exception:  # noqa: BLE001 - untrusted verifier boundary
            # Third-party verifier failures are never evidence of authenticity.
            report["signature_verified"] = False
        if not report["signature_verified"]:
            fail("invalid_signature")
    root = _normalize_darwin_root_alias(Path(bundle_dir).absolute())
    declared = set()
    try:
        actual = _inventory(root)
        for item in files:
            if not isinstance(item, dict):
                fail("invalid_entry")
                continue
            name = _name(item.get("relative_path"))
            if name in declared:
                fail("duplicate_file", name)
                continue
            declared.add(name)
            role = item.get("role")
            if not _role_matches(name, role) or (
                expected_roles is not None and expected_roles.get(name) != role
            ):
                fail("role_mismatch", name)
            if item.get("trust_root_version", version) != version:
                fail("unknown_trust_root_version", name)
            if name not in actual:
                fail("missing_file", name)
                continue
            measured = _measure(root / name)
            checked.append({"relative_path": name, "role": role, **measured})
            if item.get("sha256") != measured["sha256"]:
                fail("sha256_mismatch", name)
            if "size_bytes" in item and item["size_bytes"] != measured["size_bytes"]:
                fail("size_mismatch", name)
        if expected_roles is not None and set(expected_roles) != declared:
            fail("role_map_mismatch")
        if strict:
            for name in sorted(actual - declared):
                fail("unexpected_file", name)
    except (OSError, ValueError):
        fail("unsafe_or_unreadable_path")
    report["verified"] = not findings
    return report
