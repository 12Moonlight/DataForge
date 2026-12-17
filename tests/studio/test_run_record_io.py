"""Exercise the process-wide Studio run I/O guard without a Windows race."""

import json
from dataclasses import replace
from pathlib import Path
from queue import Queue
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from dataforge_workbench.studio import models, service, service_eval
from dataforge_workbench.studio.models import StudioRunRecord


def _service(workspace):
    studio = service.StudioService.__new__(service.StudioService)
    studio.runs_dir = workspace / "studio" / "runs"
    return studio


def _record():
    return StudioRunRecord(
        run_id="ft-test",
        kind="finetune",
        status="running_training",
        execution_mode="local",
        base_model="fixture",
        runtime_spec="fixture",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


@pytest.mark.parametrize("reader", ["direct", "list", "eval"])
@pytest.mark.parametrize("first", ["read", "write"])
def test_windows_run_reads_and_publish_do_not_overlap(tmp_path, monkeypatch, reader, first):
    writer, consumer = _service(tmp_path), _service(tmp_path)
    old = _record()
    new = replace(old, status="completed")
    path = writer.runs_dir / f"{old.run_id}.json"
    # Keep the real service methods and one shared mutex, but no background
    # thread should depend on filesystem progress or an executor's final join.
    encoded = json.dumps(old.to_dict())

    inside = Event()
    release = Event()
    second = Queue()
    results = Queue()

    class ObservedLock:
        def __init__(self):
            self.lock = Lock()

        def __enter__(self):
            if not self.lock.acquire(blocking=False):
                second.put("waiting for the other run I/O")
                if not self.lock.acquire(timeout=5):
                    raise AssertionError("contended run I/O fixture lock did not release")

        def __exit__(self, *args):
            self.lock.release()

    def observe(operation):
        if operation == first:
            inside.set()
            assert release.wait(5), "run I/O fixture barrier did not release"
        else:
            second.put("entered run I/O")

    read_text = Path.read_text
    is_file = Path.is_file
    is_dir = Path.is_dir
    glob = Path.glob

    def save(target, payload):
        nonlocal encoded
        assert target == path
        observe("write")
        encoded = payload

    def read(target, *args, **kwargs):
        if target != path:
            return read_text(target, *args, **kwargs)
        observe("read")
        return encoded

    def read_eval(target):
        assert target == path
        observe("read")
        return json.loads(encoded)

    def list_files(target, pattern, *args, **kwargs):
        if target == writer.runs_dir:
            assert pattern == "*.json"
            return iter((path,))
        return glob(target, pattern, *args, **kwargs)

    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(models, "sys", windows)
    monkeypatch.setattr(service, "sys", windows)
    monkeypatch.setattr(models, "_WINDOWS_RUN_RECORD_LOCK", ObservedLock(), raising=False)
    monkeypatch.setattr(service, "atomic_write_text", save)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "is_file", lambda target: target == path or is_file(target))
    monkeypatch.setattr(Path, "is_dir", lambda target: target == writer.runs_dir or is_dir(target))
    monkeypatch.setattr(Path, "glob", list_files)
    monkeypatch.setattr(service_eval, "_read_json_file", read_eval)

    def read_status():
        if reader == "direct":
            return consumer._load_run(old.run_id).status
        if reader == "list":
            return consumer.runs_list()["runs"][0]["status"]
        return service_eval._load_run(tmp_path, old.run_id)[0].status

    def work(operation, run):
        try:
            results.put((operation, run(), None))
        except BaseException as error:
            results.put((operation, None, error))

    operations = {"read": read_status, "write": lambda: writer._save_run(new)}
    other = "read" if first == "write" else "write"
    started = []
    try:
        for operation in (first, other):
            thread = Thread(target=work, args=(operation, operations[operation]), daemon=True)
            thread.start()
            started.append(thread)
            if operation == first:
                assert inside.wait(5), "first run I/O fixture task did not start"
        assert second.get(timeout=5) == "waiting for the other run I/O"
    finally:
        release.set()
        deadline = monotonic() + 5
        for thread in started:
            thread.join(timeout=max(0, deadline - monotonic()))
        assert all(not thread.is_alive() for thread in started), "run I/O fixture thread did not finish"

    outcomes = {}
    for _ in started:
        operation, value, error = results.get_nowait()
        if error is not None:
            raise error
        outcomes[operation] = value
    assert outcomes == {"read": old.status if first == "read" else new.status, "write": None}

def test_windows_run_read_still_reports_permission_denied(tmp_path, monkeypatch):
    studio = _service(tmp_path)
    record = _record()
    studio._save_run(record)
    monkeypatch.setattr(models, "sys", SimpleNamespace(platform="win32"))
    error = PermissionError(13, "fixture denied")
    attempts = []

    def denied(path, *args, **kwargs):
        attempts.append(path)
        raise error

    with monkeypatch.context() as patches:
        patches.setattr(Path, "read_text", denied)
        with pytest.raises(PermissionError) as result:
            studio._load_run(record.run_id)
        assert result.value is error
        assert attempts == [studio.runs_dir / f"{record.run_id}.json"]
    assert studio._load_run(record.run_id) == record


def test_posix_run_io_does_not_take_the_windows_guard(tmp_path, monkeypatch):
    class UnexpectedLock:
        def __enter__(self):
            raise AssertionError("Windows-only run I/O guard")

    monkeypatch.setattr(models, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(models, "_WINDOWS_RUN_RECORD_LOCK", UnexpectedLock(), raising=False)
    studio = _service(tmp_path)
    record = _record()
    studio._save_run(record)
    assert studio._load_run(record.run_id) == record
