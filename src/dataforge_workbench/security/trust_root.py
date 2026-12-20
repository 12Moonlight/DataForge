"""Offline verification. Keep the pinned manifest and public key outside the bundle."""

from __future__ import annotations

import hashlib
import json
import os
import re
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


def verify_minisign_signature(
    payload: bytes,
    signature: str,
    public_key: str,
    *,
    minisign_bin: str | None = None,
) -> bool:
    """Verify detached minisign text against independently pinned public key text."""
    if not isinstance(signature, str) or not signature.strip():
        return False
    if not isinstance(public_key, str) or not public_key.strip():
        return False
    binary = (minisign_bin or "minisign").strip() or "minisign"
    try:
        with tempfile.TemporaryDirectory() as directory:
            message = Path(directory) / "manifest"
            message.write_bytes(payload)
            sig = message.with_suffix(".minisig")
            sig.write_text(signature, encoding="utf-8")
            return (
                subprocess.run(
                    [
                        binary,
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
    require_signature: bool = True,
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
    wants_signature = (
        require_signature
        or any(arg is not None for arg in (signature, public_key, signature_verifier))
        or "signature" in manifest
    )
    if wants_signature:
        has_sig = isinstance(signature, str) and bool(signature.strip())
        has_key = isinstance(public_key, str) and bool(public_key.strip())
        if not has_sig or not has_key:
            report["signature_verified"] = False
            fail("missing_signature" if require_signature else "invalid_signature")
        else:
            verifier = signature_verifier or verify_minisign_signature
            try:
                payload = json.dumps(
                    manifest, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
                report["signature_verified"] = bool(
                    verifier(payload, signature, public_key) is True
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
            checked.append(
                {"relative_path": name, "role": role, "trust_root_version": version, **measured}
            )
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


_RELEASE_META_FILES = frozenset(
    ("RELEASE.json", "RELEASE.json.minisig", "SHA256SUMS.txt", "SHA256SUMS.txt.minisig")
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-f]{64})  ([^\r\n]+)$")
_MAX_RELEASE_META_BYTES = 1024 * 1024


def _read_bounded_artifact_bytes(path: Path, max_bytes: int = _MAX_RELEASE_META_BYTES) -> bytes:
    with open_artifact_file(path) as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink != 1 or info.st_size > max_bytes:
            raise ValueError("Metadata artifact exceeds size limit or is hardlinked")
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Metadata artifact exceeds size limit")
        return data


def _strict_json_object_bytes(raw: bytes) -> dict:
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj

    def reject_constant(_value):
        raise ValueError("Invalid JSON constant")

    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_fields,
        parse_constant=reject_constant,
    )
    if not isinstance(parsed, dict):
        raise ValueError("JSON root must be an object")
    return parsed


def _canonical_release_filename(name: object) -> str:
    if not isinstance(name, str) or not name or "/" in name or "\\" in name:
        raise ValueError("Invalid release filename")
    if external_relative_path(name).as_posix() != name or Path(name).name != name:
        raise ValueError("Unsafe release filename")
    return name


def verify_release_bundle(
    release_dir,
    *,
    public_key=None,
    signature_verifier=None,
    minisign_bin=None,
):
    """Verify a GitHub Release directory matching `.github/workflows/release_artifacts.rb`."""
    findings = []
    checked = []
    report = {
        "schema": "dataforge.trust_root.release_verify.v1",
        "verified": False,
        "version": None,
        "findings": findings,
        "checked_files": checked,
        "signature_verified": False,
        "release_json_signature_verified": False,
        "sha256sums_signature_verified": False,
        "revocation_checked_online": False,
    }

    def fail(code, name=""):
        findings.append(
            SecurityFinding("HIGH", code, name, code.replace("_", " ")).to_dict()
        )

    root = _normalize_darwin_root_alias(Path(release_dir).absolute())
    try:
        actual = _inventory(root)
    except (OSError, ValueError):
        fail("unsafe_or_unreadable_path")
        return report

    missing_meta = [name for name in sorted(_RELEASE_META_FILES) if name not in actual]
    if missing_meta:
        for name in missing_meta:
            fail("missing_file", name)
        return report

    try:
        release_bytes = _read_bounded_artifact_bytes(root / "RELEASE.json")
        release_sig = _read_bounded_artifact_bytes(root / "RELEASE.json.minisig").decode("utf-8")
        sums_bytes = _read_bounded_artifact_bytes(root / "SHA256SUMS.txt")
        sums_sig = _read_bounded_artifact_bytes(root / "SHA256SUMS.txt.minisig").decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        fail("unsafe_or_unreadable_path")
        return report

    if not isinstance(public_key, str) or not public_key.strip():
        fail("missing_signature")
        return report

    def _verify_sig(payload: bytes, sig_text: str) -> bool:
        if signature_verifier is not None:
            return signature_verifier(payload, sig_text, public_key) is True
        return verify_minisign_signature(
            payload, sig_text, public_key, minisign_bin=minisign_bin
        )

    for label, payload, sig_text, field_key in (
        ("RELEASE.json", release_bytes, release_sig, "release_json_signature_verified"),
        ("SHA256SUMS.txt", sums_bytes, sums_sig, "sha256sums_signature_verified"),
    ):
        try:
            sig_ok = bool(sig_text.strip() and _verify_sig(payload, sig_text))
        except Exception:  # noqa: BLE001 - untrusted verifier boundary
            sig_ok = False
        report[field_key] = sig_ok
        if not sig_ok:
            fail("invalid_signature", label)

    report["signature_verified"] = (
        report["release_json_signature_verified"]
        and report["sha256sums_signature_verified"]
    )
    if not report["signature_verified"]:
        return report

    release_map: dict[str, str] = {}
    try:
        release_doc = _strict_json_object_bytes(release_bytes)
        version = release_doc.get("version")
        assets = release_doc.get("assets")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("Invalid release version")
        report["version"] = version
        if not isinstance(assets, list) or not assets:
            raise ValueError("Invalid release assets")
        seen_release_keys: set[str] = set()
        for entry in assets:
            if not isinstance(entry, dict):
                raise ValueError("Invalid release asset entry")
            filename = _canonical_release_filename(entry.get("filename"))
            digest = entry.get("sha256")
            if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest):
                raise ValueError("Invalid asset sha256")
            key = destination_key(filename)
            if key in seen_release_keys:
                raise ValueError("Duplicate release filename")
            seen_release_keys.add(key)
            release_map[filename] = digest
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        fail("invalid_manifest", "RELEASE.json")
        return report

    sums_map: dict[str, str] = {}
    try:
        sums_text = sums_bytes.decode("utf-8")
        seen_sums_keys: set[str] = set()
        for raw_line in sums_text.splitlines():
            if not raw_line:
                continue
            match = _SHA256SUMS_LINE_RE.fullmatch(raw_line)
            if not match:
                raise ValueError("Malformed SHA256SUMS line")
            digest, raw_name = match.groups()
            filename = _canonical_release_filename(raw_name)
            key = destination_key(filename)
            if key in seen_sums_keys:
                raise ValueError("Duplicate SHA256SUMS filename")
            seen_sums_keys.add(key)
            sums_map[filename] = digest
        if not sums_map:
            raise ValueError("Empty SHA256SUMS.txt")
    except (UnicodeDecodeError, ValueError):
        fail("invalid_manifest", "SHA256SUMS.txt")
        return report

    if release_map != sums_map:
        fail("manifest_mismatch", "SHA256SUMS.txt")
        return report

    present_assets = sorted(name for name in actual if name not in _RELEASE_META_FILES)
    verified_asset_count = 0
    try:
        for name in present_assets:
            if name not in release_map:
                fail("unexpected_file", name)
                continue
            measured = _measure(root / name)
            checked.append({"relative_path": name, "role": "release_asset", **measured})
            verified_asset_count += 1
            if measured["sha256"] != release_map[name]:
                fail("sha256_mismatch", name)
    except (OSError, ValueError):
        fail("unsafe_or_unreadable_path")

    if verified_asset_count == 0:
        fail("missing_file")

    report["verified"] = not findings
    return report
