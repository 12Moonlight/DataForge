from __future__ import annotations

import dataclasses
import socket
import sqlite3
from pathlib import Path

import pytest

from dataforge_workbench.artifacts.local import LocalArtifactStore
from dataforge_workbench.datasets import DeterministicQAStage
from dataforge_workbench.datasets.common import canonical_bytes, digest_id, iter_jsonl
from dataforge_workbench.datasets.models import (
    AcceptedTrainingRecord,
    DatasetStageError,
    QAFinding,
    QAResult,
    QAResultArtifact,
    TrainingCandidate,
    TrainingCandidateArtifact,
    TrainingRecordArtifact,
)
from dataforge_workbench.datasets.wire import (
    accepted_dict,
    candidate_dict,
    candidate_from_dict,
    qa_dict,
    qa_from_dict,
)
from dataforge_workbench.domain.artifact import Artifact, ArtifactRef
from dataforge_workbench.domain.review import ReviewAction, ReviewDecision
from dataforge_workbench.executors._coordinator import StageCommitCoordinator, StagePlan
from dataforge_workbench.pipeline.stage import StageContext
from dataforge_workbench.reviews import (
    ReplacementCandidateInput,
    ReplacementCandidateStage,
    ReviewCoordinator,
    ReviewSelectionInput,
    ReviewSelectionStage,
)
from dataforge_workbench.reviews.models import DecisionEvidenceArtifact
from dataforge_workbench.reviews.replacement import replacement_lineage_hash
from dataforge_workbench.reviews.wire import decision_id, qa_identity
from dataforge_workbench.state import (
    ReviewRegistrationConflict,
    ReviewRepository,
    ReviewTransitionInvalid,
    ReviewVersionConflict,
    SQLiteStateRepository,
    StateError,
)


def _candidate(input_value: str = "") -> TrainingCandidate:
    identity = {
        "schema": "dataforge.training-candidate.v1",
        "mode": "source_only",
        "source_record_id": "record-1",
        "source_asset_id": "asset-1",
        "source_group_id": "asset-1",
        "input": input_value,
        "target": None,
        "teacher_request_id": None,
    }
    return TrainingCandidate(
        candidate_id=digest_id("training-candidate", identity),
        mode="source_only",
        source_record_id="record-1",
        source_asset_id="asset-1",
        source_group_id="asset-1",
        input=input_value,
        target=None,
        teacher_request_id=None,
        teacher_provider_id=None,
        teacher_model_id=None,
        teacher_prompt_id=None,
        teacher_prompt_version=None,
        lineage={
            "record_artifact_id": "record-artifact",
            "record_artifact_hash": "sha256:" + "1" * 64,
            "teacher_result_artifact_id": None,
            "teacher_result_artifact_hash": None,
            "teacher_batch_identity": None,
            "teacher_attempt": None,
        },
    )


def _qa(candidate: TrainingCandidate) -> QAResult:
    findings = () if candidate.input else (QAFinding("M7-QA-001", "REJECT", "empty_input"),)
    value = QAResult(
        qa_result_id="",
        candidate_id=candidate.candidate_id,
        source_record_id=candidate.source_record_id,
        source_group_id=candidate.source_group_id,
        status="ACCEPT" if not findings else "REJECT",
        findings=findings,
        qa_policy_id="qa-policy:test",
    )
    return dataclasses.replace(value, qa_result_id=qa_identity(value))


def _publish(store: LocalArtifactStore, artifact_id: str, row: dict, schema: str, metadata: dict, provenance: dict | None = None):
    payload = canonical_bytes(row) + b"\n"
    temp = store.put_temp()
    temp.write(payload)
    temp.close()
    ref = store.publish_atomic(temp, artifact_id=artifact_id)
    return Artifact(
        artifact_id,
        ref.content_hash,
        len(payload),
        "application/x-ndjson",
        schema,
        "1",
        metadata=metadata,
        provenance=provenance or {},
    ), ref


def _setup(tmp_path: Path, input_value: str = ""):
    store = LocalArtifactStore(tmp_path / "artifacts")
    candidate = _candidate(input_value)
    qa = _qa(candidate)
    record_artifact = Artifact("record-artifact", "sha256:" + "1" * 64, 0, "application/x-ndjson")
    candidate_artifact, candidate_ref = _publish(
        store,
        "candidate-a",
        candidate_dict(candidate),
        "dataforge.training-candidate.ndjson",
        {"candidate_count": 1, "mode": "source_only"},
        {"record_artifact_id": "record-artifact", "record_artifact_hash": "sha256:" + "1" * 64},
    )
    qa_artifact, qa_ref = _publish(
        store,
        "qa-a",
        qa_dict(qa),
        "dataforge.qa-result.ndjson",
        {"candidate": 1, "qa_policy_id": qa.qa_policy_id},
    )
    candidates = TrainingCandidateArtifact(candidate_artifact, candidate_ref, 1, "source_only", record_artifact, None)
    qas = QAResultArtifact(qa_artifact, qa_ref, 1, 0 if qa.status == "REJECT" else 1, 1 if qa.status == "REJECT" else 0, 0)
    selection = next(ReviewSelectionStage(store).process([ReviewSelectionInput(candidates, qas)], StageContext()))
    return store, candidates, qas, selection


def _publish_rows(
    store: LocalArtifactStore,
    artifact_id: str,
    rows: list[dict],
    schema: str,
    metadata: dict,
    provenance: dict | None = None,
):
    temp = store.put_temp()
    for row in rows:
        temp.write(canonical_bytes(row) + b"\n")
    temp.close()
    ref = store.publish_atomic(temp, artifact_id=artifact_id)
    return Artifact(
        artifact_id,
        ref.content_hash,
        store.stat(ref).size_bytes,
        "application/x-ndjson",
        schema,
        "1",
        metadata=metadata,
        provenance=provenance or {},
    ), ref


def _candidate_at(index: int, input_value: str | None = None) -> TrainingCandidate:
    input_value = input_value if input_value is not None else f"input-{index}"
    source_asset_id = f"asset-{index}"
    identity = {
        "schema": "dataforge.training-candidate.v1",
        "mode": "source_only",
        "source_record_id": f"record-{index}",
        "source_asset_id": source_asset_id,
        "source_group_id": source_asset_id,
        "input": input_value,
        "target": None,
        "teacher_request_id": None,
    }
    return TrainingCandidate(
        candidate_id=digest_id("training-candidate", identity),
        mode="source_only",
        source_record_id=f"record-{index}",
        source_asset_id=source_asset_id,
        source_group_id=source_asset_id,
        input=input_value,
        target=None,
        teacher_request_id=None,
        teacher_provider_id=None,
        teacher_model_id=None,
        teacher_prompt_id=None,
        teacher_prompt_version=None,
        lineage={
            "record_artifact_id": f"record-artifact-{index}",
            "record_artifact_hash": f"sha256:{index + 1:064d}",
            "teacher_result_artifact_id": None,
            "teacher_result_artifact_hash": None,
            "teacher_batch_identity": None,
            "teacher_attempt": None,
        },
    )


def _qa_for(candidate: TrainingCandidate, status: str = "ACCEPT") -> QAResult:
    findings = ()
    if status == "REJECT":
        findings = (QAFinding("M7-QA-001", "REJECT", "invalid_input"),)
    elif status == "SUSPICIOUS":
        findings = (QAFinding("M7-QA-013", "SUSPICIOUS", "duplicate_payload"),)
    value = QAResult(
        qa_result_id="",
        candidate_id=candidate.candidate_id,
        source_record_id=candidate.source_record_id,
        source_group_id=candidate.source_group_id,
        status=status,
        findings=findings,
        qa_policy_id="qa-policy:test",
    )
    return dataclasses.replace(value, qa_result_id=qa_identity(value))


def _multi_setup(tmp_path: Path, statuses: list[str], qa_order: list[int] | None = None):
    store = LocalArtifactStore(tmp_path / "artifacts")
    candidates = [_candidate_at(index) for index in range(len(statuses))]
    qas = [_qa_for(candidate, status) for candidate, status in zip(candidates, statuses, strict=True)]
    qa_order = qa_order or list(range(len(qas)))
    candidate_artifact, candidate_ref = _publish_rows(
        store,
        "candidates",
        [candidate_dict(candidate) for candidate in candidates],
        "dataforge.training-candidate.ndjson",
        {"candidate_count": len(candidates), "mode": "source_only"},
    )
    qa_artifact, qa_ref = _publish_rows(
        store,
        "qa",
        [qa_dict(qas[index]) for index in qa_order],
        "dataforge.qa-result.ndjson",
        {"candidate_count": len(qas), "qa_policy_id": "qa-policy:test"},
    )
    record_artifact = Artifact("record-artifact", "sha256:" + "1" * 64, 0, "application/x-ndjson")
    candidate_value = TrainingCandidateArtifact(candidate_artifact, candidate_ref, len(candidates), "source_only", record_artifact, None)
    qa_value = QAResultArtifact(
        qa_artifact,
        qa_ref,
        len(qas),
        sum(qa.status == "ACCEPT" for qa in qas),
        sum(qa.status == "REJECT" for qa in qas),
        sum(qa.status == "SUSPICIOUS" for qa in qas),
    )
    selection = next(ReviewSelectionStage(store).process([ReviewSelectionInput(candidate_value, qa_value)], StageContext()))
    return store, candidate_value, qa_value, selection, candidates, qas


def _edit_flow(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    state = SQLiteStateRepository(tmp_path / "state.sqlite")
    coordinator = ReviewCoordinator(state, store)
    item = coordinator.register_selection(selection, candidates, qas)[0]
    package = coordinator.export_package(selection, candidates, qas)
    row = {
        "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
        "expected_version": 1, "action": "EDIT", "edit_value": {"input": "fixed", "target": None},
        "reason_codes": ["MANUAL_REPAIR"], "reviewer_ref": "operator",
    }
    coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))
    evidence_row = state._connection.execute(
        "SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'"
    ).fetchone()
    evidence_artifact = state.get_artifact(evidence_row["artifact_id"])
    evidence = DecisionEvidenceArtifact(
        evidence_artifact,
        ArtifactRef(evidence_artifact.artifact_id, evidence_artifact.content_hash),
        1,
        package.package_id,
    )
    replacement = next(ReplacementCandidateStage(store).process([ReplacementCandidateInput(candidates, qas, evidence)], StageContext()))
    return store, state, coordinator, candidates, qas, item, package, evidence, replacement


def _replacement_copy(store: LocalArtifactStore, replacement, artifact_id: str, *, rows: list[dict] | None = None, provenance: dict | None = None):
    if rows is None:
        with store.open(replacement.ref) as stream:
            rows = list(iter_jsonl(stream))
    artifact, ref = _publish_rows(
        store,
        artifact_id,
        rows,
        "dataforge.training-candidate.ndjson",
        dict(replacement.artifact.metadata),
        provenance if provenance is not None else dict(replacement.artifact.provenance),
    )
    return dataclasses.replace(replacement, artifact=artifact, ref=ref)


def _reqa_outputs(store: LocalArtifactStore, replacement, status: str):
    with store.open(replacement.ref) as stream:
        candidate = candidate_from_dict(next(iter_jsonl(stream)))
    qa = _qa_for(candidate, status)
    qa_artifact, qa_ref = _publish_rows(
        store,
        f"reqa-{status.lower()}",
        [qa_dict(qa)],
        "dataforge.qa-result.ndjson",
        {"candidate_count": 1, "qa_policy_id": qa.qa_policy_id},
        {
            "candidate_artifact_id": replacement.artifact.artifact_id,
            "candidate_artifact_hash": replacement.ref.content_hash,
        },
    )
    accepted_rows: list[dict] = []
    record_count = 0
    if status == "ACCEPT":
        record_identity = {
            "schema": "dataforge.training-record.v1",
            "candidate_id": candidate.candidate_id,
            "qa_result_id": qa.qa_result_id,
            "source_record_id": candidate.source_record_id,
            "source_group_id": candidate.source_group_id,
            "mode": candidate.mode,
            "input": candidate.input,
            "output": candidate.target,
            "teacher_request_id": candidate.teacher_request_id,
        }
        accepted_rows = [accepted_dict(AcceptedTrainingRecord(
            training_record_id=digest_id("training-record", record_identity),
            candidate_id=candidate.candidate_id,
            qa_result_id=qa.qa_result_id,
            source_record_id=candidate.source_record_id,
            source_group_id=candidate.source_group_id,
            mode=candidate.mode,
            input=candidate.input,
            output=candidate.target,
            teacher_request_id=candidate.teacher_request_id,
        ))]
        record_count = 1
    accepted_artifact, accepted_ref = _publish_rows(
        store,
        f"accepted-{status.lower()}",
        accepted_rows,
        "dataforge.training-record.ndjson",
        {"record_count": record_count},
        {
            "qa_result_artifact_id": qa_artifact.artifact_id,
            "qa_result_artifact_hash": qa_ref.content_hash,
        },
    )
    return (
        QAResultArtifact(qa_artifact, qa_ref, 1, 0, int(status == "REJECT"), int(status == "SUSPICIOUS")),
        TrainingRecordArtifact(accepted_artifact, accepted_ref, record_count, replacement.artifact, qa_artifact),
    )


def _stage_plan(index: int, stage, value, dependencies: tuple[str, ...]) -> StagePlan:
    return StagePlan(
        stage_index=index,
        stage_class=stage.spec.stage_class,
        stage_version=stage.spec.stage_version,
        signature_schema_version="1",
        stage_signature=stage.signature(value),
        input_dependency_hashes=dependencies,
    )


def _fail_review_event_insert(state: SQLiteStateRepository) -> None:
    state._connection.execute(
        """
        CREATE TRIGGER fail_review_event_insert
        BEFORE INSERT ON review_events
        BEGIN
            SELECT RAISE(ABORT, 'forced review event failure');
        END
        """
    )


def _assert_contiguous_review_events(repository: ReviewRepository, review_id: str) -> tuple:
    events = repository.events(review_id)
    assert [event.event_seq for event in events] == list(range(1, len(events) + 1))
    return events


@pytest.mark.parametrize(
    "operation",
    ["registration", "claim", "release", "decision", "cancel", "invalidate", "replacement", "reqa"],
)
def test_review_domain_event_failure_rolls_back_state_and_audit(tmp_path: Path, operation: str):
    if operation == "registration":
        store, candidates, qas, selection = _setup(tmp_path)
        with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
            coordinator = ReviewCoordinator(state, store)
            _fail_review_event_insert(state)
            with pytest.raises(ReviewRegistrationConflict):
                coordinator.register_selection(selection, candidates, qas)
            assert coordinator.repository.list_items() == ()
            assert state._connection.execute("SELECT COUNT(*) FROM review_events").fetchone()[0] == 0
        return

    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        repository = coordinator.repository
        item = coordinator.register_selection(selection, candidates, qas)[0]

        if operation == "claim":
            _fail_review_event_insert(state)
            with pytest.raises(sqlite3.IntegrityError):
                repository.claim(item.review_id, expected_version=1, actor_ref="operator")
            after = repository.get_item(item.review_id)
            assert (after.state, after.version, after.claim_actor_ref) == ("OPEN", 1, None)
            events = _assert_contiguous_review_events(repository, item.review_id)
            assert [event.event_type for event in events] == ["ITEM_CREATED"]
            return

        if operation == "release":
            claimed = repository.claim(item.review_id, expected_version=1, actor_ref="operator")
            _fail_review_event_insert(state)
            with pytest.raises(sqlite3.IntegrityError):
                repository.release(item.review_id, expected_version=claimed.version)
            after = repository.get_item(item.review_id)
            assert (after.state, after.version, after.claim_actor_ref) == ("CLAIMED", 2, "operator")
            events = _assert_contiguous_review_events(repository, item.review_id)
            assert [event.event_type for event in events] == ["ITEM_CREATED", "CLAIMED"]
            return

        if operation == "decision":
            package = coordinator.export_package(selection, candidates, qas)
            decision = {
                "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
                "expected_version": 1, "action": "ACCEPT", "edit_value": None,
                "reason_codes": ["NO_CHANGE"], "reviewer_ref": "operator",
            }
            payload = coordinator.manual.decision_file_payload(package.package_id, [decision])
            _fail_review_event_insert(state)
            with pytest.raises(sqlite3.IntegrityError):
                coordinator.import_decision_file(package, payload)
            after = repository.get_item(item.review_id)
            assert (after.state, after.version, after.decision_id) == ("OPEN", 1, None)
            assert state._connection.execute("SELECT COUNT(*) FROM review_decisions").fetchone()[0] == 0
            events = _assert_contiguous_review_events(repository, item.review_id)
            assert [event.event_type for event in events] == ["ITEM_CREATED"]
            return

        if operation in {"cancel", "invalidate"}:
            _fail_review_event_insert(state)
            transition = repository.cancel if operation == "cancel" else repository.invalidate
            with pytest.raises(sqlite3.IntegrityError):
                transition(
                    item.review_id,
                    expected_state="OPEN",
                    expected_version=1,
                    reason_code="forced-test",
                    actor_ref="operator",
                )
            after = repository.get_item(item.review_id)
            assert (after.state, after.version) == ("OPEN", 1)
            events = _assert_contiguous_review_events(repository, item.review_id)
            assert [event.event_type for event in events] == ["ITEM_CREATED"]
            return

        edit_store, edit_state, edit_coordinator, _edit_candidates, _edit_qas, edit_item, _package, _evidence, replacement = _edit_flow(tmp_path)
        repository = edit_coordinator.repository
        decided = repository.get_item(edit_item.review_id)
        if operation == "replacement":
            _fail_review_event_insert(edit_state)
            with pytest.raises(sqlite3.IntegrityError):
                edit_coordinator.link_replacement(
                    decided.review_id,
                    replacement,
                    expected_version=decided.version,
                    decision_id=decided.decision_id or "missing",
                )
            after = repository.get_item(decided.review_id)
            assert (after.state, after.version, after.replacement_artifact_id) == ("DECIDED", 2, None)
            events = _assert_contiguous_review_events(repository, decided.review_id)
            assert [event.event_type for event in events] == ["ITEM_CREATED", "DECISION_ACCEPTED"]
            edit_state.close()
            return

        linked = edit_coordinator.link_replacement(
            decided.review_id,
            replacement,
            expected_version=decided.version,
            decision_id=decided.decision_id or "missing",
        )
        reqa, accepted = _reqa_outputs(edit_store, replacement, "ACCEPT")
        _fail_review_event_insert(edit_state)
        with pytest.raises(sqlite3.IntegrityError):
            edit_coordinator.link_reqa(
                linked.review_id,
                reqa,
                replacement_candidate_id=linked.replacement_candidate_id or "missing",
                expected_version=linked.version,
                decision_id=linked.decision_id or "missing",
                accepted_training=accepted,
            )
        after = repository.get_item(linked.review_id)
        assert (
            after.state,
            after.version,
            after.replacement_artifact_id,
            after.reqa_artifact_id,
            after.accepted_artifact_id,
        ) == ("DECIDED", 3, linked.replacement_artifact_id, None, None)
        events = _assert_contiguous_review_events(repository, linked.review_id)
        assert [event.event_type for event in events] == ["ITEM_CREATED", "DECISION_ACCEPTED", "REPLACEMENT_MATERIALIZED"]
        edit_state.close()


def _raw_selection_input(tmp_path: Path, candidate_rows: list[dict], qa_rows: list[dict]):
    store = LocalArtifactStore(tmp_path / "artifacts")
    candidate_artifact, candidate_ref = _publish_rows(
        store,
        "raw-candidates",
        candidate_rows,
        "dataforge.training-candidate.ndjson",
        {"candidate_count": len(candidate_rows), "mode": "source_only"},
    )
    qa_artifact, qa_ref = _publish_rows(
        store,
        "raw-qa",
        qa_rows,
        "dataforge.qa-result.ndjson",
        {"candidate_count": len(qa_rows), "qa_policy_id": "qa-policy:test"},
    )
    record_artifact = Artifact("record-artifact", "sha256:" + "1" * 64, 0, "application/x-ndjson")
    return store, ReviewSelectionInput(
        TrainingCandidateArtifact(candidate_artifact, candidate_ref, len(candidate_rows), "source_only", record_artifact, None),
        QAResultArtifact(qa_artifact, qa_ref, len(qa_rows), 0, 0, 0),
    )


def test_selection_excludes_accept_and_registration_is_semantic(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    assert selection.selection_count == 1
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        item = coordinator.register_selection(selection, candidates, qas)[0]
        assert item.state == "OPEN"
        assert [event.event_type for event in coordinator.repository.events(item.review_id)] == ["ITEM_CREATED"]


def test_registration_rematerialization_keeps_first_physical_trace(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        first = coordinator.register_selection(selection, candidates, qas)[0]
        candidate_b, ref_b = _publish(store, "candidate-b", candidate_dict(_candidate()), "dataforge.training-candidate.ndjson", {"candidate_count": 1, "mode": "source_only"}, {"record_artifact_id": "record-artifact", "record_artifact_hash": "sha256:" + "1" * 64})
        qa_b, qa_ref_b = _publish(store, "qa-b", qa_dict(_qa(_candidate())), "dataforge.qa-result.ndjson", {"candidate": 1, "qa_policy_id": "qa-policy:test"})
        rematerialized = type(candidates)(candidate_b, ref_b, 1, "source_only", candidates.record_artifact, None)
        rematerialized_qa = type(qas)(qa_b, qa_ref_b, 1, 1, 0, 0)
        second = coordinator.register_selection(selection, rematerialized, rematerialized_qa)[0]
        assert second.review_id == first.review_id
        assert second.version == first.version == 1
        assert second.candidate_artifact_id == first.candidate_artifact_id


def test_lifecycle_rejects_stale_version_and_preserves_audit(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        repository = ReviewRepository(state)
        item = ReviewCoordinator(state, store).register_selection(selection, candidates, qas)[0]
        claimed = repository.claim(item.review_id, expected_version=1, actor_ref="operator")
        with pytest.raises(ReviewVersionConflict):
            repository.release(item.review_id, expected_version=1)
        released = repository.release(item.review_id, expected_version=claimed.version)
        assert released.state == "OPEN"
        assert [event.event_seq for event in repository.events(item.review_id)] == [1, 2, 3]


def test_manual_edit_replacement_reenters_unchanged_qa_stage(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        row = {
            "type": "decision", "package_ordinal": 0, "review_id": items[0].review_id,
            "expected_version": 1, "action": "EDIT", "edit_value": {"input": "fixed", "target": None},
            "reason_codes": ["MANUAL_REPAIR"], "reviewer_ref": "operator",
        }
        decisions = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))
        assert decisions[0].reviewed_value["input"] == "fixed"
        evidence_row = state._connection.execute("SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'").fetchone()
        evidence = DecisionEvidenceArtifact(state.get_artifact(evidence_row["artifact_id"]), ArtifactRef(evidence_row["artifact_id"], evidence_row["content_hash"]), 1, package.package_id)
        replacement = next(ReplacementCandidateStage(store).process([ReplacementCandidateInput(candidates, qas, evidence)], StageContext()))
        assert replacement.replacement_count == 1
        assert replacement.artifact.schema_id == "dataforge.training-candidate.ndjson"
        qa_outputs = list(DeterministicQAStage(store).process([TrainingCandidateArtifact(replacement.artifact, replacement.ref, 1, "source_only", candidates.record_artifact, None)], StageContext()))
        assert qa_outputs[0].candidate_count == 1
        assert qa_outputs[0].accepted_count == 1


def test_decision_file_is_atomic_and_exact_retry_is_idempotent(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        valid = {
            "type": "decision", "package_ordinal": 0, "review_id": items[0].review_id,
            "expected_version": 1, "action": "ACCEPT", "edit_value": None,
            "reason_codes": ["NO_CHANGE"], "reviewer_ref": "operator",
        }
        accepted = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [valid]))
        assert accepted[0].reviewed_value == accepted[0].proposed_value
        version = coordinator.repository.get_item(items[0].review_id).version
        retry = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [valid]))
        assert retry[0].reviewed_value == accepted[0].reviewed_value
        assert coordinator.repository.get_item(items[0].review_id).version == version
        assert len(coordinator.repository.events(items[0].review_id)) == 2


def test_exact_semantic_retry_preserves_first_reviewer_trace(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        item = coordinator.register_selection(selection, candidates, qas)[0]
        package = coordinator.export_package(selection, candidates, qas)
        row = {
            "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
            "expected_version": 1, "action": "ACCEPT", "edit_value": None,
            "reason_codes": ["NO_CHANGE"], "reviewer_ref": "reviewer-first",
        }
        first = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))[0]
        retry_row = dict(row, reviewer_ref="reviewer-second")
        retry = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [retry_row]))[0]
        assert first.reviewer_id == retry.reviewer_id == "reviewer-first"
        assert first.provenance == retry.provenance


def test_decision_import_uses_immutable_package_bytes_not_dto_items(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        item = coordinator.register_selection(selection, candidates, qas)[0]
        package = coordinator.export_package(selection, candidates, qas)
        tampered = dataclasses.replace(package, items=({"package_ordinal": 99, "review_id": "spoof"},))
        row = {
            "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
            "expected_version": 1, "action": "REJECT", "edit_value": None,
            "reason_codes": ["INVALID"], "reviewer_ref": "operator",
        }
        result = coordinator.import_decision_file(tampered, coordinator.manual.decision_file_payload(package.package_id, [row]))[0]
        assert result.reviewed_value is None


def test_coordinator_links_replacement_and_reqa_in_order(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        item = coordinator.register_selection(selection, candidates, qas)[0]
        package = coordinator.export_package(selection, candidates, qas)
        row = {
            "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
            "expected_version": 1, "action": "EDIT", "edit_value": {"input": "fixed", "target": None},
            "reason_codes": ["MANUAL_REPAIR"], "reviewer_ref": "operator",
        }
        coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))
        evidence_row = state._connection.execute("SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'").fetchone()
        evidence = DecisionEvidenceArtifact(state.get_artifact(evidence_row["artifact_id"]), ArtifactRef(evidence_row["artifact_id"], evidence_row["content_hash"]), 1, package.package_id)
        replacement = next(ReplacementCandidateStage(store).process([ReplacementCandidateInput(candidates, qas, evidence)], StageContext()))
        linked = coordinator.link_replacement(item.review_id, replacement, expected_version=2, decision_id=item.decision_id or state._connection.execute("SELECT decision_id FROM review_items WHERE review_id=?", (item.review_id,)).fetchone()[0])
        replacement_input = TrainingCandidateArtifact(replacement.artifact, replacement.ref, 1, "source_only", candidates.record_artifact, None)
        reqa, accepted = tuple(DeterministicQAStage(store).process([replacement_input], StageContext()))
        with store.open(replacement.ref) as replacement_stream:
            replacement_row = next(iter_jsonl(replacement_stream))
        decision_id_value = linked.decision_id
        done = coordinator.link_reqa(item.review_id, reqa, replacement_candidate_id=replacement_row["candidate_id"], expected_version=3, decision_id=decision_id_value, accepted_training=accepted)
        assert done.version == 4
        assert [event.event_type for event in coordinator.repository.events(item.review_id)] == ["ITEM_CREATED", "DECISION_ACCEPTED", "REPLACEMENT_MATERIALIZED", "REQA_LINKED"]


def test_migration_four_has_only_control_columns_and_reopens(tmp_path: Path):
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        assert [row["version"] for row in state.migration_rows()] == [1, 2, 3, 4, 5, 6, 7]
        assert {"review_items", "review_decisions", "review_events"} <= state.table_names()
        columns = {
            row["name"]
            for table in ("review_items", "review_decisions", "review_events")
            for row in state._connection.execute(f"PRAGMA table_info({table})")
        }
        assert not columns & {"payload", "blob", "content", "input", "target", "original_value", "proposed_value"}


def test_review_decision_abi_and_schema_boundary_are_unchanged():
    assert [field.name for field in dataclasses.fields(ReviewDecision)] == ["review_id", "subject_id", "action", "original_value", "proposed_value", "reviewed_value", "reviewer_id", "provenance"]
    assert "dataforge.review-decision.ndjson" not in {"dataforge.review-decision-evidence.ndjson"}


def test_strict_manual_file_rejects_duplicate_keys_and_blank_lines(tmp_path: Path):
    from dataforge_workbench.reviews.manual import (
        ManualFileReviewAdapter,
        ManualReviewFormatError,
    )

    adapter = ManualFileReviewAdapter()
    with pytest.raises(ManualReviewFormatError):
        adapter.parse_decision_file(b'{"type":"manifest","type":"manifest","schema":"dataforge.review-decision-file.ndjson@1","package_id":"p","decision_count":0}\n')
    with pytest.raises(ManualReviewFormatError):
        adapter.parse_decision_file(b'{"type":"manifest","schema":"dataforge.review-decision-file.ndjson@1","package_id":"p","decision_count":0}\n\n')


@pytest.mark.parametrize(
    ("statuses", "expected_selection"),
    [([], 0), (["ACCEPT"], 0), (["REJECT"], 1), (["REJECT", "SUSPICIOUS", "ACCEPT"], 2)],
)
def test_selection_direct_status_and_cardinality_matrix(tmp_path: Path, statuses: list[str], expected_selection: int):
    store, candidates, qas, selection, _candidate_rows, _qa_rows = _multi_setup(tmp_path, statuses)
    assert selection.candidate_count == len(statuses)
    assert selection.selection_count == expected_selection
    with store.open(selection.ref) as stream:
        rows = list(iter_jsonl(stream))
    assert len(rows) == expected_selection
    assert all(row["qa_status"] in {"REJECT", "SUSPICIOUS"} for row in rows)
    assert candidates.candidate_count == qas.candidate_count == len(statuses)


def test_selection_shuffled_qa_follows_candidate_order(tmp_path: Path):
    store, candidate_artifact, qa_artifact, selection, candidates, qas = _multi_setup(
        tmp_path,
        ["REJECT", "SUSPICIOUS", "ACCEPT", "REJECT"],
        qa_order=[3, 1, 0, 2],
    )
    with store.open(selection.ref) as stream:
        rows = list(iter_jsonl(stream))
    assert [row["candidate_id"] for row in rows] == [candidates[index].candidate_id for index in (0, 1, 3)]
    assert [row["qa_result_id"] for row in rows] == [qas[index].qa_result_id for index in (0, 1, 3)]
    repeat = next(ReviewSelectionStage(store).process([ReviewSelectionInput(candidate_artifact, qa_artifact)], StageContext()))
    assert repeat.ref.content_hash == selection.ref.content_hash


@pytest.mark.parametrize(
    ("kind", "expected_code"),
    [
        ("missing", "DF429"),
        ("unknown", "DF429"),
        ("duplicate", "DF429"),
        ("duplicate_candidate", "DF431"),
        ("duplicate_qa", "DF429"),
        ("duplicate_qa_result", "DF430"),
        ("source_lineage", "DF429"),
        ("source_group", "DF429"),
        ("status", "DF430"),
        ("finding", "DF430"),
        ("identity", "DF430"),
        ("candidate", "DF428"),
    ],
)
def test_selection_fail_closed_join_and_row_validation(tmp_path: Path, kind: str, expected_code: str):
    candidate_zero = _candidate_at(0)
    candidate_one = _candidate_at(1)
    qa_zero = _qa_for(candidate_zero)
    candidate_rows = [candidate_dict(candidate_zero), candidate_dict(candidate_one)]
    qa_rows = [qa_dict(qa_zero)]
    if kind == "unknown":
        qa_rows = [qa_dict(qa_zero), qa_dict(_qa_for(_candidate_at(9)))]
    elif kind == "duplicate":
        qa_rows = [qa_dict(qa_zero), qa_dict(qa_zero)]
    elif kind == "duplicate_candidate":
        candidate_rows = [candidate_dict(candidate_zero), candidate_dict(candidate_zero)]
    elif kind == "duplicate_qa":
        qa_rows = [qa_dict(qa_zero), qa_dict(qa_zero)]
    elif kind == "duplicate_qa_result":
        duplicate_id = qa_dict(_qa_for(candidate_one))
        duplicate_id["qa_result_id"] = qa_zero.qa_result_id
        qa_rows = [qa_dict(qa_zero), duplicate_id]
    elif kind == "source_lineage":
        row = qa_dict(qa_zero)
        row["source_record_id"] = "wrong-source"
        qa_rows = [row, qa_dict(_qa_for(candidate_one))]
    elif kind == "source_group":
        row = qa_dict(qa_zero)
        row["source_group_id"] = "wrong-group"
        qa_rows = [row, qa_dict(_qa_for(candidate_one))]
    elif kind == "status":
        invalid = dataclasses.replace(qa_zero, status="BROKEN")
        invalid = dataclasses.replace(invalid, qa_result_id=qa_identity(invalid))
        qa_rows = [qa_dict(invalid), qa_dict(_qa_for(candidate_one))]
    elif kind == "finding":
        invalid = dataclasses.replace(qa_zero, findings=(QAFinding("", "INVALID", ""),))
        invalid = dataclasses.replace(invalid, qa_result_id=qa_identity(invalid))
        qa_rows = [qa_dict(invalid), qa_dict(_qa_for(candidate_one))]
    elif kind == "identity":
        invalid = qa_dict(qa_zero)
        invalid["qa_result_id"] = "qa-result:spoofed"
        qa_rows = [invalid, qa_dict(_qa_for(candidate_one))]
    elif kind == "candidate":
        invalid = candidate_dict(candidate_zero)
        invalid["input"] = "spoofed-with-old-id"
        candidate_rows = [invalid, candidate_dict(candidate_one)]
        qa_rows = [qa_dict(qa_zero), qa_dict(_qa_for(candidate_one))]
    store, value = _raw_selection_input(tmp_path, candidate_rows, qa_rows)
    with pytest.raises(DatasetStageError) as caught:
        next(ReviewSelectionStage(store).process([value], StageContext()))
    assert caught.value.diagnostic_code == expected_code


def test_registration_rematerialization_republishes_all_three_physical_inputs(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        first = coordinator.register_selection(selection, candidates, qas)[0]
        candidate_artifact, candidate_ref = _publish_rows(
            store, "candidate-rematerialized", [candidate_dict(_candidate())],
            "dataforge.training-candidate.ndjson", dict(candidates.artifact.metadata),
            dict(candidates.artifact.provenance),
        )
        qa_artifact, qa_ref = _publish_rows(
            store, "qa-rematerialized", [qa_dict(_qa(_candidate()))],
            "dataforge.qa-result.ndjson", dict(qas.artifact.metadata),
            dict(qas.artifact.provenance),
        )
        selection_rows = list(iter_jsonl(store.open(selection.ref)))
        selection_artifact, selection_ref = _publish_rows(
            store, "selection-rematerialized", selection_rows,
            "dataforge.review-selection.ndjson", dict(selection.artifact.metadata),
            dict(selection.artifact.provenance),
        )
        rematerialized = dataclasses.replace(candidates, artifact=candidate_artifact, ref=candidate_ref)
        rematerialized_qa = dataclasses.replace(qas, artifact=qa_artifact, ref=qa_ref)
        rematerialized_selection = dataclasses.replace(selection, artifact=selection_artifact, ref=selection_ref)
        second = coordinator.register_selection(rematerialized_selection, rematerialized, rematerialized_qa)[0]
        assert second.review_id == first.review_id
        assert second.version == first.version == 1
        assert second.candidate_artifact_id == candidates.artifact.artifact_id
        assert second.qa_artifact_id == qas.artifact.artifact_id
        assert second.selection_artifact_id == selection.artifact.artifact_id
        assert [event.event_type for event in coordinator.repository.events(first.review_id)] == ["ITEM_CREATED"]


def test_review_selection_m1_cache_hit_invalidation_corrupt_miss_and_rerun(tmp_path: Path):
    store, candidates, qas, _selection, _candidate_rows, _qa_rows = _multi_setup(tmp_path, ["REJECT", "SUSPICIOUS"])
    value = ReviewSelectionInput(candidates, qas)
    stage = ReviewSelectionStage(store)
    plan = _stage_plan(0, stage, value, (candidates.ref.content_hash, qas.ref.content_hash))
    first = next(stage.process([value], StageContext()))
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = StageCommitCoordinator(state, store)
        state.create_run("selection-1", "review")
        execution = coordinator.begin_stage("selection-1", plan)
        coordinator.commit_published_outputs(execution.stage_execution_id, artifacts=(first.artifact,), outputs=(first.ref,), cache_enabled=True)
        state.create_run("selection-hit", "review")
        assert coordinator.reuse_cache("selection-hit", plan) == (first.ref,)
        store._path_for_id(first.ref.artifact_id).write_bytes(b"corrupt")
        state.create_run("selection-miss", "review")
        assert coordinator.reuse_cache("selection-miss", plan) is None
        changed_plan = dataclasses.replace(plan, input_dependency_hashes=("sha256:changed", qas.ref.content_hash))
        state.create_run("selection-invalidated", "review")
        assert coordinator.reuse_cache("selection-invalidated", changed_plan) is None
        rerun = next(stage.process([value], StageContext()))
        execution = coordinator.begin_stage("selection-miss", plan)
        coordinator.commit_published_outputs(execution.stage_execution_id, artifacts=(rerun.artifact,), outputs=(rerun.ref,), cache_enabled=True)
        assert rerun.ref.artifact_id != first.ref.artifact_id
        state.create_run("selection-recovered", "review")
        assert coordinator.reuse_cache("selection-recovered", plan) == (rerun.ref,)


def test_replacement_stage_m1_cache_hit_invalidation_corrupt_miss_and_rerun(tmp_path: Path):
    store, state, _coordinator, candidates, qas, _item, _package, evidence, _replacement = _edit_flow(tmp_path)
    value = ReplacementCandidateInput(candidates, qas, evidence)
    stage = ReplacementCandidateStage(store)
    plan = _stage_plan(0, stage, value, (candidates.ref.content_hash, qas.ref.content_hash, evidence.ref.content_hash))
    first = next(stage.process([value], StageContext()))
    try:
        coordinator = StageCommitCoordinator(state, store)
        state.create_run("replacement-1", "review")
        execution = coordinator.begin_stage("replacement-1", plan)
        coordinator.commit_published_outputs(execution.stage_execution_id, artifacts=(first.artifact,), outputs=(first.ref,), cache_enabled=True)
        state.create_run("replacement-hit", "review")
        assert coordinator.reuse_cache("replacement-hit", plan) == (first.ref,)
        store._path_for_id(first.ref.artifact_id).write_bytes(b"corrupt")
        state.create_run("replacement-miss", "review")
        assert coordinator.reuse_cache("replacement-miss", plan) is None
        changed_plan = dataclasses.replace(plan, input_dependency_hashes=("sha256:changed", qas.ref.content_hash, evidence.ref.content_hash))
        state.create_run("replacement-invalidated", "review")
        assert coordinator.reuse_cache("replacement-invalidated", changed_plan) is None
        rerun = next(stage.process([value], StageContext()))
        execution = coordinator.begin_stage("replacement-miss", plan)
        coordinator.commit_published_outputs(execution.stage_execution_id, artifacts=(rerun.artifact,), outputs=(rerun.ref,), cache_enabled=True)
        assert rerun.ref.artifact_id != first.ref.artifact_id
    finally:
        state.close()


@pytest.mark.parametrize(
    "field",
    [
        "original_candidate_artifact_hash",
        "original_qa_artifact_hash",
        "repair_policy_id",
        "replacement_lineage_hash",
        "review_decision_evidence_artifact_hash",
    ],
)
def test_link_replacement_rejects_provenance_tamper_before_repository_mutation(tmp_path: Path, field: str):
    store, state, coordinator, _candidates, _qas, item, _package, _evidence, replacement = _edit_flow(tmp_path)
    try:
        provenance = dict(replacement.artifact.provenance)
        provenance[field] = "spoofed"
        tampered = _replacement_copy(store, replacement, f"tampered-{field}", provenance=provenance)
        with pytest.raises(ValueError, match="DF446"):
            coordinator.link_replacement(
                item.review_id,
                tampered,
                expected_version=2,
                decision_id=coordinator.repository.get_item(item.review_id).decision_id or "missing",
            )
        assert coordinator.repository.get_item(item.review_id).version == 2
        assert coordinator.repository.events(item.review_id)[-1].event_type == "DECISION_ACCEPTED"
    finally:
        state.close()


def test_link_replacement_recomputes_exact_m7_candidate_and_rejects_row_tamper(tmp_path: Path):
    store, state, coordinator, _candidates, _qas, item, _package, _evidence, replacement = _edit_flow(tmp_path)
    try:
        with store.open(replacement.ref) as stream:
            tampered_row = next(iter_jsonl(stream))
        tampered_candidate = _candidate_at(99, "different-edit")
        tampered = _replacement_copy(store, replacement, "tampered-candidate", rows=[candidate_dict(tampered_candidate)])
        with pytest.raises(ValueError, match="DF446"):
            coordinator.link_replacement(
                item.review_id,
                tampered,
                expected_version=2,
                decision_id=coordinator.repository.get_item(item.review_id).decision_id or "missing",
            )
        assert tampered_row["candidate_id"] != tampered_candidate.candidate_id
        assert coordinator.repository.get_item(item.review_id).replacement_artifact_id is None
    finally:
        state.close()


def test_replacement_physical_rematerialization_is_semantic_idempotent(tmp_path: Path):
    store, state, coordinator, _candidates, _qas, item, _package, _evidence, replacement = _edit_flow(tmp_path)
    try:
        decided = coordinator.repository.get_item(item.review_id)
        linked = coordinator.link_replacement(
            item.review_id,
            replacement,
            expected_version=2,
            decision_id=decided.decision_id or "missing",
        )
        rematerialized = _replacement_copy(store, replacement, "replacement-rematerialized")
        retry = coordinator.link_replacement(
            item.review_id,
            rematerialized,
            expected_version=3,
            decision_id=linked.decision_id or "missing",
        )
        assert retry.version == linked.version == 3
        assert retry.replacement_artifact_id == replacement.artifact.artifact_id
        assert retry.replacement_artifact_id != rematerialized.artifact.artifact_id
        assert [event.event_type for event in coordinator.repository.events(item.review_id)].count("REPLACEMENT_MATERIALIZED") == 1
    finally:
        state.close()


def test_multi_edit_shared_replacement_links_each_row_and_preserves_lineage(tmp_path: Path):
    store, candidates, qas, selection, candidate_rows, qa_rows = _multi_setup(tmp_path, ["REJECT", "SUSPICIOUS"])
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        decisions = [
            {
                "type": "decision", "package_ordinal": index, "review_id": item.review_id,
                "expected_version": 1, "action": "EDIT",
                "edit_value": {"input": f"fixed-{index}", "target": None},
                "reason_codes": ["MANUAL_REPAIR"], "reviewer_ref": "operator",
            }
            for index, item in enumerate(items)
        ]
        coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, decisions))
        decided = tuple(coordinator.repository.get_item(item.review_id) for item in items)
        evidence_row = state._connection.execute(
            "SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'"
        ).fetchone()
        evidence_artifact = state.get_artifact(evidence_row["artifact_id"])
        evidence = DecisionEvidenceArtifact(
            evidence_artifact,
            ArtifactRef(evidence_artifact.artifact_id, evidence_artifact.content_hash),
            2,
            package.package_id,
        )
        replacement = next(
            ReplacementCandidateStage(store).process(
                [ReplacementCandidateInput(candidates, qas, evidence)], StageContext()
            )
        )
        assert replacement.replacement_count == 2
        with store.open(replacement.ref) as stream:
            replacement_rows = list(iter_jsonl(stream))
        assert len(replacement_rows) == 2
        expected_lineage = replacement_lineage_hash(
            {
                "original_candidate_id": candidate.candidate_id,
                "original_qa_result_id": qa.qa_result_id,
                "review_id": item.review_id,
                "decision_id": item.decision_id or "missing",
                "replacement_candidate_id": row["candidate_id"],
                "repair_policy_id": replacement.artifact.provenance["repair_policy_id"],
            }
            for item, candidate, qa, row in zip(decided, candidate_rows, qa_rows, replacement_rows, strict=True)
        )
        assert replacement.artifact.provenance["replacement_lineage_hash"] == expected_lineage

        linked = tuple(
            coordinator.link_replacement(
                item.review_id,
                replacement,
                expected_version=2,
                decision_id=item.decision_id or "missing",
            )
            for item in decided
        )
        assert [item.version for item in linked] == [3, 3]
        assert {item.replacement_artifact_id for item in linked} == {replacement.artifact.artifact_id}
        assert all(len(coordinator.repository.events(item.review_id)) == 3 for item in linked)
        assert all(
            [event.event_type for event in coordinator.repository.events(item.review_id)]
            == ["ITEM_CREATED", "DECISION_ACCEPTED", "REPLACEMENT_MATERIALIZED"]
            for item in linked
        )

        rematerialized = _replacement_copy(store, replacement, "replacement-shared-rematerialized")
        retries = tuple(
            coordinator.link_replacement(
                item.review_id,
                rematerialized,
                expected_version=3,
                decision_id=item.decision_id or "missing",
            )
            for item in linked
        )
        assert [item.version for item in retries] == [3, 3]
        assert {item.replacement_artifact_id for item in retries} == {replacement.artifact.artifact_id}
        rerun = next(
            ReplacementCandidateStage(store).process(
                [ReplacementCandidateInput(candidates, qas, evidence)], StageContext()
            )
        )
        assert rerun.ref.content_hash == replacement.ref.content_hash
        assert rerun.artifact.provenance["replacement_lineage_hash"] == expected_lineage


def test_mixed_decision_evidence_replaces_only_edit_rows(tmp_path: Path):
    store, candidates, qas, selection, candidate_rows, qa_rows = _multi_setup(
        tmp_path, ["REJECT", "SUSPICIOUS", "REJECT", "SUSPICIOUS"]
    )
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        actions = ["EDIT", "ACCEPT", "EDIT", "REJECT"]
        edits = [{"input": "fixed-0", "target": None}, None, {"input": "fixed-2", "target": None}, None]
        decisions = [
            {
                "type": "decision", "package_ordinal": index, "review_id": item.review_id,
                "expected_version": 1, "action": actions[index], "edit_value": edits[index],
                "reason_codes": ["MANUAL_REPAIR" if actions[index] == "EDIT" else "NO_CHANGE"],
                "reviewer_ref": "operator",
            }
            for index, item in enumerate(items)
        ]
        coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, decisions))
        decided = tuple(coordinator.repository.get_item(item.review_id) for item in items)
        evidence_row = state._connection.execute(
            "SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'"
        ).fetchone()
        evidence_artifact = state.get_artifact(evidence_row["artifact_id"])
        evidence = DecisionEvidenceArtifact(
            evidence_artifact,
            ArtifactRef(evidence_artifact.artifact_id, evidence_artifact.content_hash),
            4,
            package.package_id,
        )
        replacement = next(
            ReplacementCandidateStage(store).process(
                [ReplacementCandidateInput(candidates, qas, evidence)], StageContext()
            )
        )
        assert replacement.replacement_count == 2
        with store.open(replacement.ref) as stream:
            replacement_rows = list(iter_jsonl(stream))
        expected_lineage = replacement_lineage_hash(
            {
                "original_candidate_id": candidate_rows[index].candidate_id,
                "original_qa_result_id": qa_rows[index].qa_result_id,
                "review_id": decided[index].review_id,
                "decision_id": decided[index].decision_id or "missing",
                "replacement_candidate_id": row["candidate_id"],
                "repair_policy_id": replacement.artifact.provenance["repair_policy_id"],
            }
            for index, row in zip((0, 2), replacement_rows, strict=True)
        )
        assert replacement.artifact.provenance["replacement_lineage_hash"] == expected_lineage

        linked = tuple(
            coordinator.link_replacement(
                decided[index].review_id,
                replacement,
                expected_version=2,
                decision_id=decided[index].decision_id or "missing",
            )
            for index in (0, 2)
        )
        assert [item.version for item in linked] == [3, 3]
        assert all(item.replacement_artifact_id == replacement.artifact.artifact_id for item in linked)
        for index in (1, 3):
            unchanged = coordinator.repository.get_item(decided[index].review_id)
            assert unchanged.version == 2
            assert unchanged.replacement_artifact_id is None
            assert len(coordinator.repository.events(unchanged.review_id)) == 2

        rematerialized = _replacement_copy(store, replacement, "mixed-rematerialized")
        retries = tuple(
            coordinator.link_replacement(
                item.review_id,
                rematerialized,
                expected_version=3,
                decision_id=item.decision_id or "missing",
            )
            for item in linked
        )
        assert [item.version for item in retries] == [3, 3]
        assert all(item.replacement_artifact_id == replacement.artifact.artifact_id for item in retries)
        assert all(len(coordinator.repository.events(item.review_id)) == 3 for item in retries)


def test_repaired_candidates_use_real_deterministic_qa_statuses(tmp_path: Path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    original_candidates = [_candidate(""), _candidate("error "), _candidate("\n")]
    record_artifact = Artifact("record-artifact", "sha256:" + "1" * 64, 0, "application/x-ndjson")
    candidate_artifact, candidate_ref = _publish_rows(
        store,
        "real-qa-candidates",
        [candidate_dict(candidate) for candidate in original_candidates],
        "dataforge.training-candidate.ndjson",
        {"candidate_count": 3, "mode": "source_only"},
        {"record_artifact_id": record_artifact.artifact_id, "record_artifact_hash": record_artifact.content_hash},
    )
    candidates = TrainingCandidateArtifact(candidate_artifact, candidate_ref, 3, "source_only", record_artifact, None)
    original_qa, _original_accepted = tuple(DeterministicQAStage(store).process([candidates], StageContext()))
    selection = next(ReviewSelectionStage(store).process([ReviewSelectionInput(candidates, original_qa)], StageContext()))
    assert selection.selection_count == 3
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, original_qa)
        package = coordinator.export_package(selection, candidates, original_qa)
        edits = ["clean", "error", ""]
        decisions = [
            {
                "type": "decision", "package_ordinal": index, "review_id": item.review_id,
                "expected_version": 1, "action": "EDIT",
                "edit_value": {"input": edits[index], "target": None},
                "reason_codes": ["MANUAL_REPAIR"], "reviewer_ref": "operator",
            }
            for index, item in enumerate(items)
        ]
        coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, decisions))
        evidence_row = state._connection.execute(
            "SELECT * FROM artifacts WHERE schema_id = 'dataforge.review-decision-evidence.ndjson'"
        ).fetchone()
        evidence_artifact = state.get_artifact(evidence_row["artifact_id"])
        evidence = DecisionEvidenceArtifact(
            evidence_artifact,
            ArtifactRef(evidence_artifact.artifact_id, evidence_artifact.content_hash),
            3,
            package.package_id,
        )
        replacement = next(
            ReplacementCandidateStage(store).process(
                [ReplacementCandidateInput(candidates, original_qa, evidence)], StageContext()
            )
        )
        repaired = TrainingCandidateArtifact(
            replacement.artifact,
            replacement.ref,
            replacement.replacement_count,
            "source_only",
            record_artifact,
            None,
        )
        real_qa, accepted = tuple(DeterministicQAStage(store).process([repaired], StageContext()))
        with store.open(replacement.ref) as stream:
            repaired_rows = list(iter_jsonl(stream))
        with store.open(real_qa.ref) as stream:
            qa_rows = [qa_from_dict(row) for row in iter_jsonl(stream)]
        assert [result.status for result in qa_rows] == ["ACCEPT", "SUSPICIOUS", "REJECT"]
        assert [result.candidate_id for result in qa_rows] == [row["candidate_id"] for row in repaired_rows]
        assert (real_qa.accepted_count, real_qa.suspicious_count, real_qa.rejected_count) == (1, 1, 1)
        assert accepted.record_count == 1


def test_repository_replacement_conflict_uses_df446_and_bad_ref_uses_df445(tmp_path: Path):
    _store, state, coordinator, _candidates, _qas, item, _package, _evidence, replacement = _edit_flow(tmp_path)
    try:
        decided = coordinator.repository.get_item(item.review_id)
        linked = coordinator.link_replacement(
            item.review_id,
            replacement,
            expected_version=2,
            decision_id=decided.decision_id or "missing",
        )
        with pytest.raises(Exception) as conflict:
            coordinator.repository.link_replacement(
                item.review_id,
                expected_version=3,
                decision_id=linked.decision_id or "missing",
                replacement_candidate_id="different-candidate",
                artifact=replacement.ref,
            )
        assert conflict.value.diagnostic_code == "DF446"
        with pytest.raises(Exception) as bad_ref:
            coordinator.repository.link_replacement(
                item.review_id,
                expected_version=3,
                decision_id=linked.decision_id or "missing",
                replacement_candidate_id=linked.replacement_candidate_id or "missing",
                artifact=ArtifactRef(replacement.ref.artifact_id, "sha256:" + "0" * 64),
            )
        assert bad_ref.value.diagnostic_code == "DF445"
    finally:
        state.close()


@pytest.mark.parametrize("status", ["ACCEPT", "SUSPICIOUS", "REJECT"])
def test_reqa_status_matrix_same_retry_conflict_and_restart(tmp_path: Path, status: str):
    store, state, coordinator, _candidates, _qas, item, _package, _evidence, replacement = _edit_flow(tmp_path)
    state_path = tmp_path / "state.sqlite"
    try:
        decided = coordinator.repository.get_item(item.review_id)
        linked = coordinator.link_replacement(
            item.review_id,
            replacement,
            expected_version=2,
            decision_id=decided.decision_id or "missing",
        )
        reqa, accepted = _reqa_outputs(store, replacement, status)
        linked_reqa = coordinator.link_reqa(
            item.review_id,
            reqa,
            replacement_candidate_id=linked.replacement_candidate_id or "missing",
            expected_version=3,
            decision_id=linked.decision_id or "missing",
            accepted_training=accepted,
        )
        assert linked_reqa.version == 4
        retry = coordinator.link_reqa(
            item.review_id,
            reqa,
            replacement_candidate_id=linked.replacement_candidate_id or "missing",
            expected_version=4,
            decision_id=linked.decision_id or "missing",
            accepted_training=accepted,
        )
        assert retry.version == 4
        assert len(coordinator.repository.events(item.review_id)) == 4
        conflict_reqa, conflict_accepted = _reqa_outputs(store, replacement, "SUSPICIOUS" if status != "SUSPICIOUS" else "REJECT")
        with pytest.raises(Exception) as conflict:
            coordinator.link_reqa(
                item.review_id,
                conflict_reqa,
                replacement_candidate_id=linked.replacement_candidate_id or "missing",
                expected_version=4,
                decision_id=linked.decision_id or "missing",
                accepted_training=conflict_accepted,
            )
        assert conflict.value.diagnostic_code == "DF448"
    finally:
        state.close()
    with SQLiteStateRepository(state_path) as reopened:
        reopened_item = ReviewRepository(reopened).get_item(item.review_id)
        assert reopened_item.version == 4
        assert reopened_item.reqa_result_id is not None
        assert [event.event_seq for event in ReviewRepository(reopened).events(item.review_id)] == [1, 2, 3, 4]


def test_lifecycle_legal_illegal_restart_stale_concurrent_and_audit_sequence(tmp_path: Path):
    store, candidates, qas, selection = _setup(tmp_path)
    state_path = tmp_path / "state.sqlite"
    first = SQLiteStateRepository(state_path)
    second = SQLiteStateRepository(state_path)
    try:
        item = ReviewCoordinator(first, store).register_selection(selection, candidates, qas)[0]
        first_repo = ReviewRepository(first)
        second_repo = ReviewRepository(second)
        claimed = first_repo.claim(item.review_id, expected_version=1, actor_ref="worker-a")
        with pytest.raises(ReviewVersionConflict):
            second_repo.claim(item.review_id, expected_version=1, actor_ref="worker-b")
    finally:
        second.close()
        first.close()
    with SQLiteStateRepository(state_path) as reopened:
        repository = ReviewRepository(reopened)
        released = repository.release(item.review_id, expected_version=claimed.version, actor_ref="worker-a")
        cancelled = repository.cancel(item.review_id, expected_state="OPEN", expected_version=released.version, reason_code="manual", actor_ref="worker-a")
        assert cancelled.state == "CANCELLED"
        with pytest.raises(ReviewTransitionInvalid):
            repository.cancel(item.review_id, expected_state="CANCELLED", expected_version=cancelled.version, reason_code="again")
        with pytest.raises(ReviewVersionConflict):
            repository.claim(item.review_id, expected_version=1, actor_ref="stale")
        events = repository.events(item.review_id)
        assert [event.event_type for event in events] == ["ITEM_CREATED", "CLAIMED", "RELEASED", "CANCELLED"]
        assert [event.event_seq for event in events] == [1, 2, 3, 4]


def test_manual_partial_subset_exact_retry_new_decision_and_terminal_conflict(tmp_path: Path):
    store, candidates, qas, selection, _candidate_rows, _qa_rows = _multi_setup(tmp_path, ["REJECT", "SUSPICIOUS"])
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        row_one = {
            "type": "decision", "package_ordinal": 0, "review_id": items[0].review_id,
            "expected_version": 1, "action": "ACCEPT", "edit_value": None,
            "reason_codes": ["NO_CHANGE"], "reviewer_ref": "reviewer-a",
        }
        row_two = {
            "type": "decision", "package_ordinal": 1, "review_id": items[1].review_id,
            "expected_version": 1, "action": "REJECT", "edit_value": None,
            "reason_codes": ["INVALID"], "reviewer_ref": "reviewer-a",
        }
        partial = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row_one]))
        assert partial[0].reviewed_value == partial[0].proposed_value
        assert coordinator.repository.get_item(items[1].review_id).state == "OPEN"
        mixed = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row_one, row_two]))
        assert mixed[1].reviewed_value is None
        assert all(coordinator.repository.get_item(item.review_id).version == 2 for item in items)
        retry = coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row_one, row_two]))
        assert [value.reviewed_value for value in retry] == [mixed[0].reviewed_value, None]
        conflicting = dict(row_one, action="REJECT", reason_codes=["SECOND_DECISION"])
        with pytest.raises(ReviewTransitionInvalid) as caught:
            coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [conflicting]))
        assert caught.value.diagnostic_code == "DF439"
        assert len(coordinator.repository.events(items[0].review_id)) == 2


@pytest.mark.parametrize("mutation", ["unknown", "wrong_review", "stale_version"])
def test_manual_unknown_wrong_and_stale_rows_fail_closed(tmp_path: Path, mutation: str):
    store, candidates, qas, selection = _setup(tmp_path)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        item = coordinator.register_selection(selection, candidates, qas)[0]
        package = coordinator.export_package(selection, candidates, qas)
        row = {
            "type": "decision", "package_ordinal": 0, "review_id": item.review_id,
            "expected_version": 1, "action": "ACCEPT", "edit_value": None,
            "reason_codes": ["NO_CHANGE"], "reviewer_ref": "operator",
        }
        if mutation == "unknown":
            row["package_ordinal"] = 9
        elif mutation == "wrong_review":
            row["review_id"] = "review:unknown"
        else:
            row["expected_version"] = 2
        with pytest.raises(ValueError, match="DF443"):
            coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))
        assert coordinator.repository.get_item(item.review_id).state == "OPEN"
        assert coordinator.repository.get_item(item.review_id).version == 1


def test_lifecycle_covers_open_invalid_claimed_cancel_and_stale_operations(tmp_path: Path):
    store, candidates, qas, selection, _candidate_rows, _qa_rows = _multi_setup(
        tmp_path, ["REJECT", "SUSPICIOUS", "REJECT", "SUSPICIOUS"]
    )
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        repository = coordinator.repository

        invalid = repository.invalidate(items[0].review_id, expected_state="OPEN", expected_version=1, reason_code="bad_input")
        assert invalid.state == "INVALID"
        with pytest.raises(ReviewTransitionInvalid):
            repository.invalidate(items[0].review_id, expected_state="INVALID", expected_version=2)

        claimed = repository.claim(items[1].review_id, expected_version=1, actor_ref="worker")
        with pytest.raises(ReviewVersionConflict):
            repository.release(items[1].review_id, expected_version=1)
        with pytest.raises(ReviewVersionConflict):
            repository.cancel(items[1].review_id, expected_state="CLAIMED", expected_version=1)
        cancelled = repository.cancel(items[1].review_id, expected_state="CLAIMED", expected_version=claimed.version, reason_code="manual")
        assert cancelled.state == "CANCELLED"

        claimed_again = repository.claim(items[2].review_id, expected_version=1, actor_ref="worker")
        with pytest.raises(ReviewVersionConflict):
            repository.invalidate(items[2].review_id, expected_state="CLAIMED", expected_version=1)
        released = repository.release(items[2].review_id, expected_version=claimed_again.version)
        with pytest.raises(ReviewVersionConflict):
            repository.cancel(items[2].review_id, expected_state="OPEN", expected_version=claimed_again.version)
        assert repository.cancel(items[2].review_id, expected_state="OPEN", expected_version=released.version, reason_code="manual").state == "CANCELLED"

        claimed_for_decision = repository.claim(items[3].review_id, expected_version=1, actor_ref="worker")
        assert claimed_for_decision.version == 2
        row = {
            "type": "decision", "package_ordinal": 3, "review_id": items[3].review_id,
            "expected_version": 1, "action": "ACCEPT", "edit_value": None,
            "reason_codes": ["NO_CHANGE"], "reviewer_ref": "operator",
        }
        with pytest.raises(ReviewVersionConflict) as stale:
            coordinator.import_decision_file(package, coordinator.manual.decision_file_payload(package.package_id, [row]))
        assert stale.value.diagnostic_code == "DF444"


def test_manual_multi_row_later_failure_rolls_back_entire_batch(tmp_path: Path):
    store, candidates, qas, selection, _candidate_rows, _qa_rows = _multi_setup(tmp_path, ["REJECT", "SUSPICIOUS"])
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        evidence_artifact = Artifact(
            "batch-evidence", "sha256:" + "2" * 64, 0, "application/x-ndjson",
            "dataforge.review-decision-evidence.ndjson", "1",
        )

        def request(item, candidate_id: str, ordinal: int):
            current = ReviewAction.ACCEPT
            current_id = decision_id(
                review_id=item.review_id,
                candidate_id=candidate_id,
                qa_result_id=item.qa_result_id,
                expected_item_version=1,
                action=current,
                edit_value=None,
                reason_codes=("NO_CHANGE",),
            )
            return {
                "review_id": item.review_id,
                "decision_id": current_id,
                "candidate_id": candidate_id,
                "qa_result_id": item.qa_result_id,
                "expected_item_version": 1,
                "action": current.value,
                "semantic_hash": current_id,
                "edit_value_hash": None,
                "reason_codes": ("NO_CHANGE",),
                "decision_evidence_artifact": evidence_artifact,
                "decision_evidence_ref": ArtifactRef(evidence_artifact.artifact_id, evidence_artifact.content_hash),
                "decision_ordinal": ordinal,
                "review_package_id": package.package_id,
                "review_package_artifact": package.artifact,
                "actor_ref": "operator",
            }

        valid = request(items[0], items[0].candidate_id, 0)
        invalid = request(items[1], "wrong-candidate", 1)
        with pytest.raises(ReviewRegistrationConflict) as caught:
            coordinator.repository.accept_decisions((valid, invalid))
        assert caught.value.diagnostic_code == "DF438"
        assert all(coordinator.repository.get_item(item.review_id).state == "OPEN" for item in items)
        assert all(len(coordinator.repository.events(item.review_id)) == 1 for item in items)
        with pytest.raises(StateError):
            state.get_artifact(evidence_artifact.artifact_id)


def test_review_repair_socket_blocked_streaming_guard_and_large_workload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def blocked_socket(*_args, **_kwargs):
        raise AssertionError("network is outside Review/Repair scope")

    monkeypatch.setattr(socket, "socket", blocked_socket)
    statuses = ["SUSPICIOUS" if index % 4 == 0 else "REJECT" for index in range(128)]
    store, candidates, qas, selection, _candidate_rows, _qa_rows = _multi_setup(tmp_path, statuses)
    with SQLiteStateRepository(tmp_path / "state.sqlite") as state:
        coordinator = ReviewCoordinator(state, store)
        items = coordinator.register_selection(selection, candidates, qas)
        package = coordinator.export_package(selection, candidates, qas)
        assert len(items) == 128
        assert package.item_count == 128
    production = "\n".join(
        Path(path).read_text(encoding="utf-8")
        for path in (
            "src/dataforge_workbench/reviews/coordinator.py",
            "src/dataforge_workbench/reviews/selection.py",
            "src/dataforge_workbench/reviews/replacement.py",
        )
    )
    assert ".read()" not in production
    assert ".read(-1)" not in production
    assert "list(iter_jsonl" not in production
    assert "payload.split" not in production
    assert "SQLite never stores payload" in production
