"""Lightweight map snapshots. Evidence lives in independently hashed sidecars."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import PureWindowsPath

from .schema import (
    ExperimentNode,
    InputFileRef,
    MapValidationError,
    SourceCitation,
    validate_research_map,
    workspace_path,
)

SCHEMA_VERSION_V2 = "2.0"
PROFILES = ("algo.deterministic", "ml.train_merge", "eval.benchmark")
UI_STATES = ("UNVERIFIED", "SPEC_LOCKED", "VERIFIED", "STALE_OR_FAILED")
SOURCE_FIDELITY_LEVELS = ("tex_verbatim", "html_mathml", "text_only", "source_missing")


def canonical_bytes(data):
    return json.dumps(
        data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def valid_hash(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-fA-F]{64}", value))


def check_hashes(*values):
    if any(v != "" and not valid_hash(v) for v in values):
        raise MapValidationError("Invalid SHA-256")


def check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w-][\w.-]*", value):
        raise MapValidationError("Invalid project or claim ID")
    return value


@dataclass
class SourcePin:
    arxiv_id: str = ""
    arxiv_version: str = ""
    repo_url: str = ""
    repo_commit_sha: str = ""
    raw_source_sha256: str = ""
    extracted_text_sha256: str = ""
    math_fidelity: str = "source_missing"

    def __post_init__(self):
        check_hashes(self.raw_source_sha256, self.extracted_text_sha256)
        if self.math_fidelity not in SOURCE_FIDELITY_LEVELS or not all(
            isinstance(x, str) for x in vars(self).values()
        ):
            raise MapValidationError("Invalid source pin")


@dataclass
class FidelityRef:
    claim_id: str
    path: str
    sha256: str
    ui_state: str = "UNVERIFIED"
    reason_code: str = "unverified"

    def __post_init__(self):
        check_id(self.claim_id)
        check_hashes(self.sha256)
        if self.ui_state not in UI_STATES or not isinstance(self.reason_code, str):
            raise MapValidationError("Invalid fidelity state")
        if (
            not isinstance(self.path, str)
            or not self.path.strip()
            or PureWindowsPath(self.path).anchor
        ):
            raise MapValidationError("Expected relative sidecar path")
        workspace_path(self.path)


@dataclass
class InvalidationHashes:
    source_hash: str = ""
    spec_hash: str = ""
    function_ast_hash: str = ""

    def __post_init__(self):
        check_hashes(*vars(self).values())


@dataclass
class ResearchMapV2:
    id: str
    title: str
    profile: str
    nodes: list[ExperimentNode]
    sources: list[SourceCitation]
    source_pin: SourcePin
    fidelity_refs: list[FidelityRef]
    invalidation: InvalidationHashes
    schema_version: str = SCHEMA_VERSION_V2
    input_files: list[InputFileRef] = field(default_factory=list)
    has_code: bool = False
    executable: bool = False
    draft_status: str | None = None
    findings: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def validate_research_map_v2(data, workspace_root=None) -> ResearchMapV2:
    if isinstance(data, ResearchMapV2):
        data = data.to_dict()
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != SCHEMA_VERSION_V2
        or data.get("profile") not in PROFILES
    ):
        raise MapValidationError("Invalid v2 version or profile")
    fields = data.copy()
    check_id(fields.get("id"))
    seen = set()
    try:
        profile = fields.pop("profile")
        pin = SourcePin(**fields.pop("source_pin"))
        hashes = InvalidationHashes(**fields.pop("invalidation"))
        items = fields.pop("fidelity_refs")
        if not isinstance(items, list):
            raise MapValidationError("Expected fidelity refs list")
        refs = [FidelityRef(**r) for r in items]
        for ref in refs:
            if (
                ref.claim_id in seen
                or ".secrets" in PureWindowsPath(ref.path.lower()).parts
            ):
                raise MapValidationError("Duplicate or unsafe sidecar")
            seen.add(ref.claim_id)
            workspace_path(ref.path, workspace_root)
    except (KeyError, TypeError) as exc:
        raise MapValidationError("Invalid v2 metadata") from exc
    fields["schema_version"] = "1.0"
    base = validate_research_map(fields, workspace_root)
    return ResearchMapV2(
        **(vars(base) | {"schema_version": SCHEMA_VERSION_V2}),
        profile=profile,
        source_pin=pin,
        invalidation=hashes,
        fidelity_refs=refs,
    )


def compute_function_ast_hash(source_code: str, symbol_name: str) -> str:
    try:
        body = ast.parse(source_code).body
    except SyntaxError as exc:
        raise ValueError("Invalid Python source") from exc
    *parents, name = symbol_name.split(".")
    for parent in parents:
        classes = [n for n in body if isinstance(n, ast.ClassDef) and n.name == parent]
        if len(classes) != 1:
            raise ValueError("Unknown or ambiguous class")
        body = classes[0].body
    matches = [
        n
        for n in body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    ]
    if len(matches) != 1:
        raise ValueError("Unknown or ambiguous function")
    node = matches[0]
    if ast.get_docstring(node, clean=False) is not None:
        node.body.pop(0)
    return sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()
