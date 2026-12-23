"""Sidecar bytes are authoritative. Never trust a cached VERIFIED label."""

import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..studio.models import atomic_write_text
from .contracts import (
    HASH_FIELDS,
    ClaimFidelityRecord,
    compute_spec_hash,
    evaluate_claim_ui_state,
)
from .receipt_broker import verify_broker_receipt
from .schema import workspace_path
from .schema_v2 import FidelityRef, canonical_bytes, check_id


def fidelity_directory(workspace_root, project_id):
    root = Path(workspace_root)
    folder = root / "research_map" / (check_id(project_id) + ".fidelity")
    if root.is_symlink() or folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError("Unsafe fidelity directory")
    return workspace_path(folder.absolute(), root)


def _path(root, pid, cid):
    path = fidelity_directory(root, pid) / (check_id(cid) + ".json")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Unsafe sidecar")
    return workspace_path(path, root)


def _validate(root, data):
    record = ClaimFidelityRecord.from_dict(data)
    for binding in record.symbol_bindings:
        if not isinstance(binding.file_path, str) or "\x00" in binding.file_path:
            raise ValueError("Invalid binding path")
        workspace_path(binding.file_path, root)
    return record


def save_claim_fidelity(workspace_root, project_id, record):
    if isinstance(record, ClaimFidelityRecord):
        record = record.to_dict()
    record = _validate(workspace_root, record)
    path = _path(workspace_root, project_id, record.claim_id)
    payload = canonical_bytes(record.to_dict())
    # Isolate the writer's predictable temporary filename from workspace entries.
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / "claim.json"
        atomic_write_text(staged, payload.decode())
        staged.replace(path)
    return sha256(payload).hexdigest()


def _read(root, pid, cid):
    raw = _path(root, pid, cid).read_bytes()
    record = _validate(root, json.loads(raw))
    if record.claim_id != cid:
        raise ValueError("Sidecar ID mismatch")
    return record, sha256(raw).hexdigest()


def load_claim_fidelity(workspace_root, project_id, claim_id, expected_sha256=None):
    record, digest = _read(workspace_root, project_id, claim_id)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Sidecar hash mismatch")
    return record


def receipt_matches(root, pid, record):
    receipt = record.broker_receipt
    if not verify_broker_receipt(root, receipt):
        return False
    hashes = asdict(record.invalidation)
    return (
        receipt.get("project_id") == pid
        and receipt.get("claim_id") == record.claim_id
        and receipt.get("profile") == record.profile
        and all(hashes.values())
        and receipt.get("invalidation") == hashes
        and hashes["spec_hash"] == compute_spec_hash(record)
    )


def fidelity_ref(root, pid, record, digest):
    state, reason = evaluate_claim_ui_state(
        record, receipt_verified=receipt_matches(root, pid, record)
    )
    path = _path(root, pid, record.claim_id).relative_to(Path(root).resolve())
    return FidelityRef(record.claim_id, path.as_posix(), digest, state, reason)


def list_claim_fidelity_refs(workspace_root, project_id):
    refs = []
    for path in sorted(fidelity_directory(workspace_root, project_id).glob("*.json")):
        record, digest = _read(workspace_root, project_id, path.stem)
        refs.append(fidelity_ref(workspace_root, project_id, record, digest))
    return refs


def checked_ref(root, rmap, ref):
    """Re-evaluate cached labels against the exact sidecar bytes and local key."""
    record = load_claim_fidelity(root, rmap.id, ref.claim_id, ref.sha256)
    fresh = fidelity_ref(root, rmap.id, record, ref.sha256)
    if record.profile != rmap.profile or fresh.path != ref.path:
        raise ValueError("Sidecar metadata mismatch")
    if ref.ui_state == "STALE_OR_FAILED":
        return ref
    for level, key in HASH_FIELDS.items():
        required = getattr(record.expected_hashes, key) or getattr(
            rmap.invalidation, key
        )
        if required and required != getattr(record.invalidation, key):
            fresh.ui_state = "STALE_OR_FAILED"
            fresh.reason_code = "stale_" + level
            break
    return fresh
