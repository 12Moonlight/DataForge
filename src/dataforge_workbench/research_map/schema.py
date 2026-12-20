"""Version 1 research maps contain data only. No code is loaded from citations."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

SCHEMA_VERSION = "1.0"


class MapValidationError(ValueError):
    """Malformed map data, including missing or incorrectly typed JSON fields."""


@dataclass
class SourceCitation:
    id: str
    title: str
    url: str
    section: str = ""
    equation: str = ""
    code_ref: str = ""
    notes: str = ""


@dataclass
class ExperimentNode:
    id: str
    title: str
    parent_id: str | None = None
    depends_on: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    sources: list[str] = field(default_factory=list)
    executable: bool = False


@dataclass
class InputFileRef:
    path: str
    sha256: str
    role: str


@dataclass
class ResearchMap:
    id: str
    title: str
    nodes: list[ExperimentNode]
    sources: list[SourceCitation]
    schema_version: str = SCHEMA_VERSION
    input_files: list[InputFileRef] = field(default_factory=list)
    has_code: bool = False
    executable: bool = False

    draft_status: str | None = None
    findings: dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        data = asdict(self)
        if self.draft_status is None:
            del data["draft_status"]
        if not self.findings:
            del data["findings"]
        return data


def workspace_path(path, workspace_root=None) -> Path:
    p = Path(path)
    win = PureWindowsPath(path)
    if ".." in win.parts or (win.anchor and not p.is_absolute()):
        raise MapValidationError(f"Path escapes workspace: {path}")
    if workspace_root is None:
        return p
    root = Path(workspace_root).resolve()
    resolved = (root / p).resolve()
    if not resolved.is_relative_to(root):
        raise MapValidationError(f"Path escapes workspace: {path}")
    return resolved


def _required(obj, *keys):
    if not isinstance(obj, dict):
        raise MapValidationError("Expected a JSON object")
    for key in keys:
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            raise MapValidationError(f"Missing or invalid {key}")


def _items(data, key):
    if not isinstance(data.get(key), list):
        raise MapValidationError(f"Missing or invalid {key}")
    return data[key]


def validate_input_files(items, workspace_root=None):
    refs = []
    for item in _items({"input_files": items}, "input_files"):
        _required(item, "path", "sha256", "role")
        if not re.fullmatch("[0-9a-fA-F]{64}", item["sha256"]):
            raise MapValidationError("Invalid sha256")
        workspace_path(item["path"], workspace_root)
        refs.append(_construct(InputFileRef, item))
    return refs


def _construct(cls, data):
    try:
        return cls(**data)
    except TypeError as exc:
        raise MapValidationError(f"Invalid {cls.__name__}: {exc}") from exc


def _check_graph(nodes):
    visiting, done = set(), set()

    def visit(key):
        if key in visiting:
            raise MapValidationError(f"Dependency or parent cycle at {key}")
        if key not in nodes:
            raise MapValidationError(f"Unknown node reference: {key}")
        if key in done:
            return
        visiting.add(key)
        node = nodes[key]
        if node.parent_id is not None:
            visit(node.parent_id)
        for dep in node.depends_on:
            visit(dep)
        visiting.remove(key)
        done.add(key)

    for key in nodes:
        visit(key)


def validate_research_map(data: dict | ResearchMap, workspace_root=None) -> ResearchMap:
    if isinstance(data, ResearchMap):
        data = data.to_dict()
    _required(data, "id", "title", "schema_version")
    if data["schema_version"] != SCHEMA_VERSION:
        raise MapValidationError("Unsupported schema_version")
    sources = {}
    for item in _items(data, "sources"):
        _required(item, "id", "title", "url")
        source = _construct(SourceCitation, item)
        if source.id in sources:
            raise MapValidationError(f"Duplicate source ID: {source.id}")
        if not all(isinstance(v, str) for v in item.values()):
            raise MapValidationError("Citation fields must be strings")
        if source.code_ref and not source.code_ref.startswith(("https://", "http://")):
            workspace_path(source.code_ref.split("::", 1)[0], workspace_root)
        sources[source.id] = source

    nodes = {}
    for item in _items(data, "nodes"):
        _required(item, "id", "title")
        node = _construct(ExperimentNode, item)
        if node.id in nodes:
            raise MapValidationError(f"Duplicate node ID: {node.id}")
        for key in ("depends_on", "sources"):
            refs = getattr(node, key)
            if not isinstance(refs, list) or not all(isinstance(v, str) for v in refs):
                raise MapValidationError(f"Invalid {key} references")
        if set(node.sources) - sources.keys():
            raise MapValidationError(f"Unknown source on {node.id}")
        if node.parent_id is not None and not isinstance(node.parent_id, str):
            raise MapValidationError("Invalid parent_id")
        if not isinstance(node.parameters, dict) or not isinstance(node.notes, str):
            raise MapValidationError("Invalid parameters or notes")
        if not isinstance(node.executable, bool):
            raise MapValidationError("Invalid executable flag")
        nodes[node.id] = node
    _check_graph(nodes)
    result = _construct(
        ResearchMap,
        {
            **data,
            "nodes": list(nodes.values()),
            "sources": list(sources.values()),
            "input_files": validate_input_files(
                data.get("input_files", []), workspace_root
            ),
        },
    )
    if not isinstance(result.has_code, bool) or not isinstance(result.executable, bool):
        raise MapValidationError("Invalid has_code or executable flag")
    if not isinstance(result.findings, dict) or result.draft_status not in (
        None,
        "needs_review",
    ):
        raise MapValidationError("Invalid draft metadata")
    if (result.draft_status or not result.has_code) and (
        result.executable or any(n.executable for n in result.nodes)
    ):
        raise MapValidationError("A draft or map without code cannot be executable")
    try:
        json.dumps(data, allow_nan=False)
    except TypeError as exc:
        raise MapValidationError("Expected JSON data") from exc
    return result
