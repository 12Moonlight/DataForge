"""One atomic JSON snapshot per project, serialized across writers by a local file lock."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import file_digest
from pathlib import Path
from uuid import uuid4

from ..state.locks import LocalFileLock
from ..studio.models import atomic_write_text
from .schema import validate_input_files, validate_research_map, workspace_path

STORE_VERSION = "1.0"


class RevisionConflictError(ValueError):
    """The caller edited an older project snapshot."""


def _branch(project, key):
    if key not in project["branches"]:
        raise ValueError(f"Unknown branch: {key}")
    return project["branches"][key]


class ResearchMapStore:
    """Branch patches replace top-level parameters. The initial branch is 'main'."""

    def __init__(self, workspace_root):
        self.root = Path(workspace_root).resolve()

    def _path(self, project_id, suffix=".json"):
        if not isinstance(project_id, str) or not re.fullmatch(
            r"[\w-][\w.-]*", project_id
        ):
            raise ValueError("Invalid project ID")
        return workspace_path(Path("research_map") / (project_id + suffix), self.root)

    def _write(self, project):
        atomic_write_text(
            self._path(project["id"]),
            json.dumps(project, ensure_ascii=False, allow_nan=False, indent=2),
        )

    def create_project(self, rmap):
        rmap = validate_research_map(rmap, self.root)
        params = (
            rmap.nodes[0].parameters
            if len(rmap.nodes) == 1
            else {node.id: node.parameters for node in rmap.nodes}
        )
        project = {
            "id": rmap.id,
            "store_version": STORE_VERSION,
            "revision": 1,
            "map": rmap.to_dict(),
            "branches": {
                "main": {
                    "id": "main",
                    "name": rmap.title,
                    "parent_branch_id": None,
                    "parameters_patch": {},
                    "parameters": params,
                }
            },
            "runs": [],
        }
        return self._insert(project)

    def _insert(self, project):
        pid = project["id"]
        with LocalFileLock(self._path(pid, ".lock"), timeout=10):
            if self._path(pid).exists():
                raise ValueError("Project already exists")
            self._write(project)
        return project

    def load_project(self, project_id):
        project = json.loads(self._path(project_id).read_text(encoding="utf-8"))
        if (
            project.get("store_version") != STORE_VERSION
            or project.get("id") != project_id
        ):
            raise ValueError("Unsupported store version or mismatched project ID")
        return project

    @contextmanager
    def _edit(self, project_id, expected_revision=None):
        with LocalFileLock(self._path(project_id, ".lock"), timeout=10):
            project = self.load_project(project_id)
            current = project["revision"]
            if expected_revision is not None and expected_revision != current:
                raise RevisionConflictError(
                    f"Expected revision {expected_revision}, found {current}"
                )
            yield project
            project["revision"] += 1
            self._write(project)

    def create_branch(
        self,
        project_id,
        parent_branch_id,
        branch_id,
        name,
        parameters_patch,
        expected_revision=None,
    ):
        with self._edit(project_id, expected_revision) as project:
            parent = _branch(project, parent_branch_id)
            if (
                not isinstance(branch_id, str)
                or not branch_id.strip()
                or branch_id in project["branches"]
            ):
                raise ValueError("Invalid or duplicate branch ID")
            if not isinstance(parameters_patch, dict):
                raise TypeError("Expected parameters_patch object")
            project["branches"][branch_id] = {
                "id": branch_id,
                "name": name,
                "parent_branch_id": parent_branch_id,
                "parameters_patch": parameters_patch,
                "parameters": parent["parameters"] | parameters_patch,
            }
        return project

    def diff_branches(self, project_id, branch_a, branch_b):
        project = self.load_project(project_id)
        a, b = (_branch(project, k)["parameters"] for k in (branch_a, branch_b))
        return {
            key: {
                side: params[key]
                for side, params in (("before", a), ("after", b))
                if key in params
            }
            for key in sorted(a.keys() | b.keys())
            if key not in a or key not in b or a[key] != b[key]
        }

    def record_run(self, project_id, branch_id, run_record, expected_revision=None):
        """Snapshot the declared input hashes for this run, defaulting to the map inputs."""
        with self._edit(project_id, expected_revision) as project:
            branch = _branch(project, branch_id)
            refs = validate_input_files(
                run_record.get("input_files", project["map"]["input_files"]), self.root
            )
            run_id = run_record.get("id", uuid4().hex)
            if any(r["id"] == run_id for r in project["runs"]):
                raise ValueError("Duplicate run ID")
            project["runs"].append(
                {
                    **run_record,
                    "id": run_id,
                    "branch_id": branch_id,
                    "project_revision": project["revision"],
                    "parameters": branch["parameters"],
                    "input_files": [asdict(ref) for ref in refs],
                    "stale": False,
                    "stale_reason": None,
                }
            )
        return project

    def check_staleness(self, project_id, workspace_root=None):
        """Keep original results and hashes. Once invalidated, runs remain marked."""
        root = self.root if workspace_root is None else Path(workspace_root).resolve()
        if root != self.root:
            raise ValueError("Expected the project workspace")
        hashes = {}
        with LocalFileLock(self._path(project_id, ".lock"), timeout=10):
            project = self.load_project(project_id)
            changed = False
            for run in project["runs"]:
                if run["stale"]:
                    continue
                for ref in run["input_files"]:
                    path = workspace_path(ref["path"], root)
                    if path not in hashes:
                        try:
                            with path.open("rb") as stream:
                                hashes[path] = file_digest(stream, "sha256").hexdigest()
                        except FileNotFoundError:
                            hashes[path] = None
                    if hashes[path] != ref["sha256"].lower():
                        why = (
                            "Input missing"
                            if hashes[path] is None
                            else "SHA-256 changed"
                        )
                        run.update(stale=True, stale_reason=f"{why}: {ref['path']}")
                        changed = True
                        break
            if changed:
                project["revision"] += 1
                self._write(project)
        return project
