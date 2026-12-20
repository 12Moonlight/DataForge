"""Automatic Repair on isolated copies with regression checks and lossless undo (DF-053)."""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class RepairProposal:
    proposal_id: str
    active_path: Path
    backup_path: Path
    candidate_path: Path
    original_sha256: str
    candidate_sha256: str
    baseline_score: float
    candidate_score: float
    protected_checks_passed: bool
    regression_detected: bool
    promoted: bool = False


class AutoRepairEngine:
    """Applies candidate repairs strictly to an isolated copy until promoted."""

    def __init__(self, work_dir: Path | str) -> None:
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._proposals: dict[str, RepairProposal] = {}

    def propose_repair(
        self,
        proposal_id: str,
        active_artifact: Path | str,
        repair_fn: Callable[[Path], None],
        regression_check_fn: Callable[[Path, Path], dict[str, Any]],
    ) -> RepairProposal:
        active_path = Path(active_artifact)
        if not active_path.is_file():
            raise FileNotFoundError(f"Active artifact not found: {active_path}")

        proposal_dir = self.work_dir / proposal_id
        proposal_dir.mkdir(parents=True, exist_ok=True)
        backup_path = proposal_dir / f"backup_{active_path.name}"
        candidate_path = proposal_dir / f"candidate_{active_path.name}"

        original_sha = _sha256_file(active_path)
        shutil.copy2(active_path, backup_path)
        shutil.copy2(active_path, candidate_path)

        repair_fn(candidate_path)
        candidate_sha = _sha256_file(candidate_path)

        check = regression_check_fn(active_path, candidate_path)
        baseline_score = float(check["baseline_score"])
        candidate_score = float(check["candidate_score"])
        protected_ok = bool(check.get("protected_checks_passed", True))
        regression_detected = (not protected_ok) or (candidate_score < baseline_score)

        proposal = RepairProposal(
            proposal_id=proposal_id,
            active_path=active_path,
            backup_path=backup_path,
            candidate_path=candidate_path,
            original_sha256=original_sha,
            candidate_sha256=candidate_sha,
            baseline_score=baseline_score,
            candidate_score=candidate_score,
            protected_checks_passed=protected_ok,
            regression_detected=regression_detected,
            promoted=False,
        )
        self._proposals[proposal_id] = proposal
        return proposal

    def promote(self, proposal_id: str, *, confirm: bool = False) -> dict[str, Any]:
        proposal = self._proposals[proposal_id]
        if not confirm:
            raise PermissionError("Explicit confirm=True is required to promote a repair")
        if proposal.regression_detected:
            raise ValueError("Cannot promote repair proposal with detected regression")
        shutil.copy2(proposal.candidate_path, proposal.active_path)
        proposal.promoted = True
        return {
            "proposal_id": proposal_id,
            "promoted": True,
            "active_sha256": _sha256_file(proposal.active_path),
            "original_sha256": proposal.original_sha256,
        }

    def undo(self, proposal_id: str) -> dict[str, Any]:
        proposal = self._proposals[proposal_id]
        shutil.copy2(proposal.backup_path, proposal.active_path)
        restored_sha = _sha256_file(proposal.active_path)
        proposal.promoted = False
        return {
            "proposal_id": proposal_id,
            "restored": restored_sha == proposal.original_sha256,
            "restored_sha256": restored_sha,
            "original_sha256": proposal.original_sha256,
        }
