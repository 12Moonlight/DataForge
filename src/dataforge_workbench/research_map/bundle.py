"""Portable snapshots. Read two fixed JSON members in memory, never extract files."""

import json
import stat
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from zipfile import BadZipFile, ZipFile, ZipInfo

from .schema import validate_input_files, validate_research_map, workspace_path
from .store import STORE_VERSION, ResearchMapStore

_LIMIT = 32 * 1024 * 1024


def _encode(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _manifest(payload):
    return {
        "format": "research-map-v1",
        "auto_execute": False,
        "sha256": {"project.json": sha256(payload).hexdigest()},
    }


def _relative(name, root):
    if (
        PureWindowsPath(name).anchor
        or "\\" in name
        or ":" in name
        or ".secrets" in Path(name.lower()).parts
    ):
        raise ValueError("Expected portable workspace path")
    path = workspace_path(name, root)
    if path != root / name:
        raise ValueError("Symlink in workspace path")
    return path


def _validate(project, root):
    if not isinstance(project, dict) or project.get("store_version") != STORE_VERSION:
        raise ValueError("Invalid project snapshot")
    rmap = validate_research_map(project.get("map"), root)
    branches = project.get("branches")
    if (
        rmap.id != project.get("id")
        or not isinstance(branches, dict)
        or not branches
        or not isinstance(project.get("runs"), list)
        or type(project.get("revision")) is not int
    ):
        raise ValueError("Invalid project metadata")
    valid_parents = {None, *branches}
    for key, branch in branches.items():
        if (
            not key.strip()
            or not isinstance(branch, dict)
            or branch.get("id") != key
            or not isinstance(branch.get("name"), str)
            or not isinstance(branch.get("parameters"), dict)
            or not isinstance(branch.get("parameters_patch"), dict)
            or not isinstance(branch.get("parent_branch_id"), (str, type(None)))
            or branch.get("parent_branch_id") not in valid_parents
        ):
            raise ValueError("Invalid branch")
    for citation in rmap.sources:
        if citation.code_ref and not citation.code_ref.startswith(
            ("https://", "http://")
        ):
            _relative(citation.code_ref.split("::", 1)[0], root)
    refs = list(rmap.input_files)
    for run in project["runs"]:
        if (
            not isinstance(run, dict)
            or not isinstance(run.get("branch_id"), str)
            or run["branch_id"] not in branches
            or not isinstance(run.get("stale"), bool)
            or not isinstance(run.get("id"), str)
        ):
            raise ValueError("Invalid run")
        refs.extend(validate_input_files(run.get("input_files"), root))
    return {ref.path: _relative(ref.path, root) for ref in refs}


def pack_experiment_bundle(
    store, project_id, out_path, *, branch_ids=None, include_runs=True
):
    """Write a new ZIP under the workspace. Inputs remain references only."""
    out = workspace_path(out_path, store.root)
    if out != store.root / out_path or ".secrets" in out.as_posix().lower().split("/"):
        raise ValueError("Unsafe bundle destination")
    # V1 bundles never need to open a v2 sidecar or the local broker key.
    project = store._read_snapshot(project_id)
    if project["store_version"] != STORE_VERSION:
        raise ValueError("Only v1 projects support this bundle format")
    branches = project["branches"]
    if isinstance(branch_ids, str):
        branch_ids = [branch_ids]
    selected = set(branches if branch_ids is None else branch_ids)
    if not selected or not selected <= branches.keys():
        raise ValueError("Expected known branches")
    project["branches"] = {key: branches[key] for key in sorted(selected)}
    for branch in project["branches"].values():
        if branch["parent_branch_id"] not in selected:
            branch["parent_branch_id"] = None
    project["runs"] = [
        run for run in project["runs"] if include_runs and run["branch_id"] in selected
    ]
    _validate(project, store.root)
    payload = _encode(project)
    if len(payload) > _LIMIT:
        raise ValueError("Project exceeds bundle size limit")
    manifest = _manifest(payload)
    out.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(out, "x") as archive:
        for name, data in (
            ("manifest.json", _encode(manifest)),
            ("project.json", payload),
        ):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, data)
    return {"path": str(out), "branch_ids": sorted(selected), **manifest}


def _read_bundle(path):
    if (
        path.is_symlink()
        or ".secrets" in path.resolve().as_posix().lower().split("/")
        or not path.is_file()
    ):
        raise ValueError("Expected regular bundle file")
    try:
        with ZipFile(path) as archive:
            if sorted(i.orig_filename for i in archive.infolist()) != [
                "manifest.json",
                "project.json",
            ]:
                raise ValueError("Unexpected bundle paths")
            for item in archive.infolist():
                kind = stat.S_IFMT(item.external_attr >> 16)
                if (
                    kind not in (0, stat.S_IFREG)
                    or item.file_size > _LIMIT
                    or item.flag_bits & 1
                    or item.compress_type != 0
                ):
                    raise ValueError("Unsafe bundle member")
            manifest = json.loads(archive.read("manifest.json"))
            payload = archive.read("project.json")
    except (BadZipFile, NotImplementedError) as exc:
        raise ValueError("Invalid bundle archive") from exc
    if manifest != _manifest(payload) or manifest["auto_execute"] is not False:
        raise ValueError("Invalid manifest or SHA-256 mismatch")
    return json.loads(payload)


def unpack_experiment_bundle(bundle_path, target_workspace, *, project_id=None):
    """Verify before inserting a new project. No commands or input contents are loaded."""
    store = ResearchMapStore(target_workspace)
    project = _read_bundle(Path(bundle_path))
    refs = _validate(project, store.root)
    if project_id is not None:
        project["id"] = project["map"]["id"] = project_id
    pid = project["id"]
    for suffix in (".json", ".lock"):
        if store._path(pid, suffix) != store.root / "research_map" / (pid + suffix):
            raise ValueError("Symlink in project destination")
    missing = sorted(name for name, path in refs.items() if not path.is_file())
    store._insert(project)
    return {
        "project_id": pid,
        "branch_ids": sorted(project["branches"]),
        "missing_components": missing,
        "auto_execute": False,
    }
