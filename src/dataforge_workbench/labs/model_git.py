"""Model Git 9-entity SQLite lineage store with provenance & lossless undo (DF-059)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

ENTITY_TABLES: tuple[str, ...] = (
    "models",
    "datasets",
    "runs",
    "branches",
    "commits",
    "artifacts",
    "evaluations",
    "merges",
    "tags",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS models (
    model_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_model TEXT NOT NULL,
    params_b REAL,
    license TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS datasets (
    dataset_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    dataset_id TEXT,
    config_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(model_id) REFERENCES models(model_id),
    FOREIGN KEY(dataset_id) REFERENCES datasets(dataset_id)
);
CREATE TABLE IF NOT EXISTS branches (
    branch_name TEXT PRIMARY KEY,
    head_commit_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commits (
    commit_id TEXT PRIMARY KEY,
    branch_name TEXT NOT NULL,
    parent_commit_id TEXT,
    model_id TEXT NOT NULL,
    dataset_id TEXT,
    run_id TEXT,
    artifact_id TEXT,
    message TEXT NOT NULL,
    reverted_from_commit_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(branch_name) REFERENCES branches(branch_name),
    FOREIGN KEY(model_id) REFERENCES models(model_id)
);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    run_id TEXT,
    kind TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    eval_id TEXT PRIMARY KEY,
    commit_id TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    metric_value REAL NOT NULL,
    split_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(commit_id) REFERENCES commits(commit_id)
);
CREATE TABLE IF NOT EXISTS merges (
    merge_id TEXT PRIMARY KEY,
    target_commit_id TEXT NOT NULL,
    source_commit_ids_json TEXT NOT NULL,
    method TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tags (
    tag_name TEXT PRIMARY KEY,
    commit_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(commit_id) REFERENCES commits(commit_id)
);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _make_id(prefix: str, payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"{prefix}_{digest[:16]}"


class ModelGitStore:
    """SQLite-backed 9-entity model experiment lineage and provenance store."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def list_tables(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [row["name"] for row in rows]

    def register_model(
        self,
        model_id: str,
        name: str,
        base_model: str,
        *,
        params_b: float | None = None,
        license_id: str | None = None,
    ) -> str:
        self._conn.execute(
            "INSERT INTO models(model_id, name, base_model, params_b, license, created_at) VALUES(?,?,?,?,?,?)",
            (model_id, name, base_model, params_b, license_id, _utc_now()),
        )
        self._conn.commit()
        return model_id

    def register_dataset(self, dataset_id: str, name: str, sha256: str, row_count: int) -> str:
        self._conn.execute(
            "INSERT INTO datasets(dataset_id, name, sha256, row_count, created_at) VALUES(?,?,?,?,?)",
            (dataset_id, name, sha256, row_count, _utc_now()),
        )
        self._conn.commit()
        return dataset_id

    def register_run(
        self,
        run_id: str,
        model_id: str,
        *,
        dataset_id: str | None = None,
        config: dict[str, Any] | None = None,
        status: str = "completed",
    ) -> str:
        self._conn.execute(
            "INSERT INTO runs(run_id, model_id, dataset_id, config_json, status, created_at) VALUES(?,?,?,?,?,?)",
            (run_id, model_id, dataset_id, json.dumps(config or {}, sort_keys=True), status, _utc_now()),
        )
        self._conn.commit()
        return run_id

    def register_artifact(
        self,
        artifact_id: str,
        *,
        run_id: str | None = None,
        kind: str,
        sha256: str,
        size_bytes: int,
    ) -> str:
        self._conn.execute(
            "INSERT INTO artifacts(artifact_id, run_id, kind, sha256, size_bytes, created_at) VALUES(?,?,?,?,?,?)",
            (artifact_id, run_id, kind, sha256, size_bytes, _utc_now()),
        )
        self._conn.commit()
        return artifact_id

    def ensure_branch(self, branch_name: str, head_commit_id: str | None = None) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO branches(branch_name, head_commit_id, created_at) VALUES(?,?,?)",
            (branch_name, head_commit_id, _utc_now()),
        )
        self._conn.commit()

    def commit(
        self,
        branch_name: str,
        *,
        model_id: str,
        message: str,
        dataset_id: str | None = None,
        run_id: str | None = None,
        artifact_id: str | None = None,
        reverted_from_commit_id: str | None = None,
    ) -> str:
        self.ensure_branch(branch_name)
        branch = self._conn.execute(
            "SELECT head_commit_id FROM branches WHERE branch_name = ?",
            (branch_name,),
        ).fetchone()
        parent = branch["head_commit_id"] if branch else None
        now = _utc_now()
        commit_id = _make_id(
            "cmt",
            {
                "branch": branch_name,
                "parent": parent,
                "model": model_id,
                "dataset": dataset_id,
                "run": run_id,
                "artifact": artifact_id,
                "message": message,
                "at": now,
            },
        )
        self._conn.execute(
            """
            INSERT INTO commits(
                commit_id, branch_name, parent_commit_id, model_id,
                dataset_id, run_id, artifact_id, message, reverted_from_commit_id, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                commit_id,
                branch_name,
                parent,
                model_id,
                dataset_id,
                run_id,
                artifact_id,
                message,
                reverted_from_commit_id,
                now,
            ),
        )
        self._conn.execute(
            "UPDATE branches SET head_commit_id = ? WHERE branch_name = ?",
            (commit_id, branch_name),
        )
        self._conn.commit()
        return commit_id

    def record_evaluation(
        self,
        eval_id: str,
        commit_id: str,
        metric_name: str,
        metric_value: float,
        *,
        split_name: str = "held_out",
    ) -> str:
        self._conn.execute(
            "INSERT INTO evaluations(eval_id, commit_id, metric_name, metric_value, split_name, created_at) VALUES(?,?,?,?,?,?)",
            (eval_id, commit_id, metric_name, metric_value, split_name, _utc_now()),
        )
        self._conn.commit()
        return eval_id

    def record_merge(
        self,
        merge_id: str,
        target_commit_id: str,
        source_commit_ids: list[str],
        method: str,
    ) -> str:
        self._conn.execute(
            "INSERT INTO merges(merge_id, target_commit_id, source_commit_ids_json, method, created_at) VALUES(?,?,?,?,?)",
            (merge_id, target_commit_id, json.dumps(source_commit_ids), method, _utc_now()),
        )
        self._conn.commit()
        return merge_id

    def create_tag(self, tag_name: str, commit_id: str) -> str:
        self._conn.execute(
            "INSERT INTO tags(tag_name, commit_id, created_at) VALUES(?,?,?)",
            (tag_name, commit_id, _utc_now()),
        )
        self._conn.commit()
        return tag_name

    def checkout(self, ref: str) -> dict[str, Any]:
        branch = self._conn.execute(
            "SELECT head_commit_id FROM branches WHERE branch_name = ?", (ref,)
        ).fetchone()
        if branch and branch["head_commit_id"]:
            commit_id = branch["head_commit_id"]
        else:
            tag = self._conn.execute(
                "SELECT commit_id FROM tags WHERE tag_name = ?", (ref,)
            ).fetchone()
            commit_id = tag["commit_id"] if tag else ref
        row = self._conn.execute(
            "SELECT * FROM commits WHERE commit_id = ?", (commit_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown ref '{ref}'")
        return dict(row)

    def trace_provenance(self, commit_id: str) -> list[dict[str, Any]]:
        chain: list[dict[str, Any]] = []
        current: str | None = commit_id
        seen: set[str] = set()
        while current is not None:
            if current in seen:
                raise ValueError(f"Provenance cycle at '{current}'")
            seen.add(current)
            row = self._conn.execute(
                "SELECT * FROM commits WHERE commit_id = ?", (current,)
            ).fetchone()
            if not row:
                raise KeyError(f"Commit '{current}' not found")
            entry = dict(row)
            entry["evaluations"] = [
                dict(e)
                for e in self._conn.execute(
                    "SELECT * FROM evaluations WHERE commit_id = ? ORDER BY eval_id",
                    (current,),
                ).fetchall()
            ]
            chain.append(entry)
            current = row["parent_commit_id"]
        return chain

    def undo_last_commit(self, branch_name: str) -> str:
        """Lossless undo: moves branch head by appending a revert commit (never deletes history)."""
        branch = self._conn.execute(
            "SELECT head_commit_id FROM branches WHERE branch_name = ?",
            (branch_name,),
        ).fetchone()
        if not branch or not branch["head_commit_id"]:
            raise ValueError(f"Branch '{branch_name}' has no commits to undo")
        head_row = self._conn.execute(
            "SELECT * FROM commits WHERE commit_id = ?",
            (branch["head_commit_id"],),
        ).fetchone()
        if not head_row or not head_row["parent_commit_id"]:
            raise ValueError("Cannot undo root commit without a parent")
        parent_row = self._conn.execute(
            "SELECT * FROM commits WHERE commit_id = ?",
            (head_row["parent_commit_id"],),
        ).fetchone()
        return self.commit(
            branch_name,
            model_id=parent_row["model_id"],
            dataset_id=parent_row["dataset_id"],
            run_id=parent_row["run_id"],
            artifact_id=parent_row["artifact_id"],
            message=f"revert {head_row['commit_id']}",
            reverted_from_commit_id=head_row["commit_id"],
        )

    def commit_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM commits").fetchone()
        return int(row["cnt"])
