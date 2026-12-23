"""Local agent presence and append-only point-and-edit proposals."""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from ..state.locks import LocalFileLock
from ..studio.models import atomic_write_text
from .store import ResearchMapStore


@contextmanager
def _registry(root, *, write=True):
    store = ResearchMapStore(root)
    with LocalFileLock(store._path("_sessions", ".lock"), timeout=10):
        path = store._path("_sessions")
        records = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(records, dict) or "store_version" in records:
            raise ValueError("Invalid session registry")
        yield records
        if write:
            atomic_write_text(
                path, json.dumps(records, allow_nan=False, sort_keys=True)
            )


def _label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty label")
    return value.strip()


def register_session(
    workspace_root, agent_name, client_kind, project_id=None, capabilities=None
) -> dict:
    if project_id is not None:
        ResearchMapStore(workspace_root).load_project(project_id)
    if capabilities is not None and not isinstance(capabilities, list):
        raise ValueError("Expected capability list")
    sid = uuid4().hex
    with _registry(workspace_root) as records:
        now = time.time()
        record = {
            "session_id": sid,
            "agent_name": _label(agent_name),
            "client_kind": _label(client_kind),
            "project_id": project_id,
            "capabilities": [_label(x) for x in capabilities or []],
            "registered_at": now,
            "last_heartbeat": now,
            "status": "active",
            "current_action": None,
        }
        records[sid] = record
    return record


def heartbeat_session(
    workspace_root, session_id, status="active", current_action=None
) -> dict:
    with _registry(workspace_root) as records:
        if session_id not in records:
            raise ValueError("Unknown session")
        record = records[session_id]
        record.update(
            last_heartbeat=time.time(),
            status=_label(status),
            current_action=None if current_action is None else _label(current_action),
        )
    return record


DEFAULT_STALE_AFTER_SECONDS = 1800


def list_sessions(workspace_root, stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS) -> list[dict]:
    if not stale_after_seconds >= 0:
        raise ValueError("Negative stale threshold")
    with _registry(workspace_root, write=False) as records:
        now = time.time()
        return [
            record | {"stale": now - record["last_heartbeat"] >= stale_after_seconds}
            for record in records.values()
        ]


def propose_revision(workspace_root, project_id, expected_revision, payload):
    if type(expected_revision) != int or not isinstance(payload, dict) or not payload:
        raise ValueError("Expected revision and proposal object")
    with ResearchMapStore(workspace_root)._edit(
        project_id, expected_revision
    ) as project:
        entry = {
            "revision": expected_revision + 1,
            "expected_revision": expected_revision,
            "proposal_id": uuid4().hex,
            "payload": payload,
        }
        project.setdefault("revision_log", []).append(entry)
    return entry


def validate_independent_audit(author_actor, auditor_actor, independent_context=False):
    same = _label(author_actor).casefold() == _label(auditor_actor).casefold()
    if type(independent_context) != bool or same and not independent_context:
        raise ValueError("Self-audit requires explicit independent context")
    return {
        "author_actor": author_actor,
        "auditor_actor": auditor_actor,
        "independent_context": independent_context,
        "warning": "Same actor in an independent context" if same else None,
    }
