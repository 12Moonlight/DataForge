"""Forge Hub selective sharing package with license, redaction, and revocation (DF-066)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from dataforge_workbench.security.secrets import redact_secret_text

ALLOWED_SHARE_LICENSES = frozenset({
    "apache-2.0",
    "mit",
    "bsd-2-clause",
    "bsd-3-clause",
    "cc-by-4.0",
    "isc",
    "unlicense",
})
_RESTRICTED_TOKENS = ("agpl", "gpl", "sspl", "non-commercial", "proprietary")
_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|api_?key|password|authorization|private_?key|refresh_?token|email|hostname|local_?path)",
    re.IGNORECASE,
)


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secret_text(value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                continue
            cleaned[k] = _scrub_value(v)
        return cleaned
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    return value


def _validate_license(license_id: str) -> str:
    norm = license_id.strip().lower()
    if not norm:
        raise ValueError("license_id is required for Forge Hub sharing")
    if any(tok in norm for tok in _RESTRICTED_TOKENS):
        raise PermissionError(f"Restricted license cannot be shared via Forge Hub: {license_id}")
    if norm not in ALLOWED_SHARE_LICENSES:
        raise PermissionError(f"Unapproved license for Forge Hub sharing: {license_id}")
    return norm


@dataclass
class ForgeHubSharePackage:
    package_id: str
    license_id: str
    source_provenance: dict[str, Any]
    selected_fields: list[str]
    payload: dict[str, Any]
    sha256: str
    created_at: str


@dataclass
class RevocationRegistry:
    revoked_ids: dict[str, str] = field(default_factory=dict)

    def revoke(self, package_id: str, reason: str = "revoked_by_owner") -> None:
        self.revoked_ids[package_id] = reason

    def is_revoked(self, package_id: str) -> bool:
        return package_id in self.revoked_ids


def create_share_package(
    bundle: dict[str, Any],
    *,
    include_fields: list[str],
    license_id: str,
    source_provenance: dict[str, Any],
) -> ForgeHubSharePackage:
    """Create a selective, redacted, provenance-bound Forge Hub share package."""
    if not include_fields:
        raise ValueError("include_fields must be non-empty")
    if not source_provenance or not source_provenance.get("origin"):
        raise ValueError("source_provenance with 'origin' is required")
    norm_license = _validate_license(license_id)

    selected: dict[str, Any] = {}
    for field_name in sorted(set(include_fields)):
        if field_name not in bundle:
            raise KeyError(f"Requested share field '{field_name}' missing from bundle")
        if _SENSITIVE_KEY_RE.search(field_name):
            continue
        selected[field_name] = _scrub_value(bundle[field_name])

    scrubbed_prov = _scrub_value(source_provenance)
    digest_core = {
        "license_id": norm_license,
        "source_provenance": scrubbed_prov,
        "payload": selected,
    }
    sha256 = hashlib.sha256(
        json.dumps(digest_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return ForgeHubSharePackage(
        package_id=f"fhub_{sha256[:16]}",
        license_id=norm_license,
        source_provenance=scrubbed_prov,
        selected_fields=sorted(selected.keys()),
        payload=selected,
        sha256=sha256,
        created_at=datetime.now(UTC).isoformat(),
    )


def revoke_package(package_id: str, registry: RevocationRegistry, *, reason: str = "revoked_by_owner") -> dict[str, Any]:
    registry.revoke(package_id, reason=reason)
    return {"package_id": package_id, "revoked": True, "reason": reason}


def verify_package_access(package: ForgeHubSharePackage, registry: RevocationRegistry) -> dict[str, Any]:
    if registry.is_revoked(package.package_id):
        return {
            "allowed": False,
            "package_id": package.package_id,
            "reason": registry.revoked_ids[package.package_id],
        }
    return {
        "allowed": True,
        "package_id": package.package_id,
        "license_id": package.license_id,
        "sha256": package.sha256,
    }
