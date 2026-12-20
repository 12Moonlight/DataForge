"""Bidirectional workspace <-> notebook config/log/result sync with secret scrubbing (DF-068).

Scoped strictly to portable experiment configs, logs, and results. Does not
duplicate or replace the existing Colab runtime execution workflow.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from dataforge_workbench.security.secrets import redact_secret_text

_SECRET_KEY_RE = re.compile(
    r"(token|secret|api_?key|password|authorization|private_?key|refresh_?token|client_?secret)",
    re.IGNORECASE,
)


def scrub_secrets(obj: Any) -> Any:
    """Recursively strip secret-bearing keys and redact secret-like strings."""
    if isinstance(obj, str):
        return redact_secret_text(obj)
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            if _SECRET_KEY_RE.search(str(key)):
                continue
            out[key] = scrub_secrets(value)
        return out
    if isinstance(obj, list):
        return [scrub_secrets(item) for item in obj]
    return obj


def export_workspace_to_notebook(
    workspace_state: dict[str, Any],
    notebook_path: Path | str,
) -> Path:
    """Export sanitized config, logs, and results into a valid .ipynb file."""
    cleaned = scrub_secrets(
        {
            "config": workspace_state.get("config", {}),
            "logs": workspace_state.get("logs", []),
            "results": workspace_state.get("results", {}),
        }
    )
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "dataforge_sync": {
                "schema_version": 1,
                "secrets_stripped": True,
                "replaces_colab_runtime": False,
            },
            "dataforge_state": cleaned,
        },
        "cells": [
            {
                "cell_type": "markdown",
                "id": "df-sync-header",
                "metadata": {},
                "source": [
                    "# DataForge Portable Sync Snapshot\n",
                    "Config, logs, and results only (credentials stripped).\n",
                ],
            },
            {
                "cell_type": "code",
                "id": "df-sync-payload",
                "execution_count": None,
                "metadata": {"tags": ["dataforge-config"]},
                "outputs": [],
                "source": [
                    f"DATAFORGE_SNAPSHOT = {json.dumps(cleaned, indent=2, sort_keys=True)}\n"
                ],
            },
        ],
    }
    out_path = Path(notebook_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(notebook, indent=2, sort_keys=True), encoding="utf-8")
    tmp_path.replace(out_path)
    return out_path


def import_notebook_to_workspace(notebook_path: Path | str) -> dict[str, Any]:
    """Import config, logs, and results from a .ipynb snapshot, scrubbing secrets."""
    raw = json.loads(Path(notebook_path).read_text(encoding="utf-8"))
    state = raw.get("metadata", {}).get("dataforge_state")
    if not isinstance(state, dict):
        raise TypeError("Notebook does not contain metadata.dataforge_state")
    cleaned = scrub_secrets(state)
    return {
        "schema_version": 1,
        "config": cleaned.get("config", {}),
        "logs": cleaned.get("logs", []),
        "results": cleaned.get("results", {}),
        "secrets_stripped": True,
    }
