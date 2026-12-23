"""Phase 4 Tier 2 handoff bridge to Model Studio / Cloud GPU (Colab & Kaggle)."""

from __future__ import annotations

import hashlib
from typing import Any

from .merge_search import VALID_MERGE_METHODS, validate_merge_method_provenance
from .schema_v2 import canonical_bytes

VALID_HANDOFF_TARGETS = ("local_mps", "local_ssh", "colab", "kaggle")


def build_studio_handoff_spec(
    project: dict[str, Any],
    branch_id: str,
    *,
    target: str = "local_ssh",
    smoke_check_report: dict[str, Any],
    merge_method: str | None = None,
    merge_recipe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a verified Model Studio / Cloud GPU job spec gated by 4 pre-GPU smoke-checks."""
    if target not in VALID_HANDOFF_TARGETS:
        raise ValueError(f"Unsupported target: {target}")
    if not isinstance(smoke_check_report, dict) or smoke_check_report.get("all_passed") is not True:
        raise ValueError("Pre-GPU smoke checks must pass before GPU handoff")
    branches = project.get("branches") if isinstance(project, dict) else None
    if not isinstance(branches, dict) or branch_id not in branches:
        raise ValueError(f"Unknown branch: {branch_id}")
    if merge_method is not None:
        if merge_method not in VALID_MERGE_METHODS:
            raise ValueError(f"Unsupported merge_method: {merge_method}")
        validate_merge_method_provenance(merge_method, merge_recipe or {})

    branch = branches[branch_id]
    spec = {
        "schema": "dataforge.paper2exec.studio_handoff.v1",
        "project_id": project["id"],
        "project_revision": project.get("revision"),
        "branch_id": branch_id,
        "branch_name": branch.get("name"),
        "target": target,
        "merge_method": merge_method,
        "merge_recipe": dict(merge_recipe or {}) if merge_method else None,
        "parameters": dict(branch.get("parameters") or {}),
        "smoke_check_verified": True,
        "smoke_check_elapsed_ms": smoke_check_report.get("elapsed_ms"),
        "requires_explicit_user_launch": True,
        "contains_secrets": False,
    }
    spec["handoff_digest"] = hashlib.sha256(canonical_bytes(spec)).hexdigest()
    return spec
