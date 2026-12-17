import gzip
import hashlib
import importlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inventory QA")
SCRIPTS = Path(__file__).resolve().parents[2] / "apps/desktop/scripts"
SIDECAR = b"ordinary synthetic sidecar member"
LIB = b"ordinary synthetic runtime member"


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("compare_deb_staging_evidence")


def _fixture(tool, tmp_path, archive_entry_mode=0o755):
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "_internal").mkdir()
    (stage / "_internal" / "lib").write_bytes(LIB)
    (stage / tool.staging.ENTRY).write_bytes(SIDECAR)
    (stage / tool.staging.ENTRY).chmod(0o700)  # Intentionally differs from normal tar mode.
    root = tool.deb.ROOT
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT) as builder:
        for parts in [root[:i] for i in range(1, len(root) + 1)] + [root + ("_internal",)]:
            row = tarfile.TarInfo("/".join(parts))
            row.type, row.mode = tarfile.DIRTYPE, 0o755
            builder.addfile(row)
        for relative, contents, mode in (
            (tool.staging.ENTRY, SIDECAR, archive_entry_mode), ("_internal/lib", LIB, 0o644)
        ):
            row = tarfile.TarInfo("/".join(root) + "/" + relative)
            row.size, row.mode = len(contents), mode
            builder.addfile(row, io.BytesIO(contents))
    entries = [("debian-binary", b"2.0\n"), ("control.tar.gz", b"opaque"),
               ("data.tar.gz", gzip.compress(stream.getvalue(), mtime=0))]
    package = bytearray(b"!<arch>\n")
    for name, body in entries:
        package.extend(f"{name+'/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(body):<10}`\n".encode())
        package.extend(body)
        if len(body) % 2:
            package.extend(b"\n")
    archive = tmp_path / "DataForge_1.1.0_amd64.deb"
    archive.write_bytes(package)
    pin = tool.staging.Identity("a" * 40, "1.1.0", archive.name, len(package),
                                hashlib.sha256(package).hexdigest())
    members = {tool.staging.ENTRY: "sidecar-executable", "_internal/lib": "runtime-member"}
    return stage, archive, pin, members


def _command(tmp_path, stage, archive, pin, members):
    expected = tmp_path / "expected.json"
    expected.write_text(json.dumps({"archive": dict(basename=pin.basename, size=pin.archive_size,
                                                   sha256=pin.archive_sha),
                                    "build_sha": pin.build_sha, "version": pin.version, "members": members}))
    return [sys.executable, str(SCRIPTS / "compare_deb_staging_evidence.py"),
            str(stage), str(archive), str(expected)]


def test_exact_archive_comparison_reports_only_unsigned_diagnostic(tmp_path, tool):
    stage, archive, pin, members = _fixture(tool, tmp_path)
    report = tool.compare(stage, archive, pin, members)
    actual = tool.deb.read_inventory(archive, pin, members)
    assert report == {
        "evidence_kind": "unsigned-deb-staging-comparison-v1",
        "signed": False, "build_sha": pin.build_sha, "version": pin.version,
        "archive": {"basename": pin.basename, "size": pin.archive_size, "sha256": pin.archive_sha},
        "canonical_inventory_sha256": hashlib.sha256(actual).hexdigest(),
        "matched_fields": ["path", "role", "size", "sha256"],
    }
    run = subprocess.run(_command(tmp_path, stage, archive, pin, members),
                         check=True, capture_output=True, timeout=10)
    assert json.loads(run.stdout) == report
    assert not run.stderr


def test_same_archive_pin_does_not_excuse_changed_staging_digest(tmp_path, tool):
    stage, archive, pin, members = _fixture(tool, tmp_path)
    (stage / "_internal" / "lib").write_bytes(b"x" * len(LIB))
    with pytest.raises(tool.staging.Refused, match="differs"):
        tool.compare(stage, archive, pin, members)
    run = subprocess.run(_command(tmp_path, stage, archive, pin, members),
                         capture_output=True, timeout=10)
    assert run.returncode != 0 and not run.stdout


def test_expected_new_staged_file_must_also_be_in_archive(tmp_path, tool):
    stage, archive, pin, members = _fixture(tool, tmp_path)
    (stage / "_internal" / "unpacked-only").write_bytes(b"extra staged bytes")
    members["_internal/unpacked-only"] = "runtime-member"
    with pytest.raises(tool.staging.Refused, match="incomplete approved sidecar subtree"):
        tool.compare(stage, archive, pin, members)


@pytest.mark.parametrize("stage_executable,archive_mode", [(False, 0o755), (True, 0o644), (True, 0o4755)])
def test_underlying_mode_policy_remains_fail_closed(tmp_path, tool, stage_executable, archive_mode):
    stage, archive, pin, members = _fixture(tool, tmp_path, archive_entry_mode=archive_mode)
    if not stage_executable:
        (stage / tool.staging.ENTRY).chmod(0o600)
    with pytest.raises(tool.staging.Refused, match="executable|mode"):
        tool.compare(stage, archive, pin, members)


def test_wrong_archive_digest_cannot_yield_a_report(tmp_path, tool):
    stage, archive, pin, members = _fixture(tool, tmp_path)
    package = archive.read_bytes()
    archive.write_bytes(package[:14] + b"?" + package[15:])
    with pytest.raises(tool.staging.Refused, match="digest mismatch"):
        tool.compare(stage, archive, pin, members)
    run = subprocess.run(_command(tmp_path, stage, archive, pin, members),
                         capture_output=True, timeout=10)
    assert run.returncode != 0 and not run.stdout


def test_legacy_unsigned_stage_envelope_is_not_an_expected_pin(tmp_path, tool):
    stage, archive, _, _ = _fixture(tool, tmp_path)
    expected = tmp_path / "legacy.json"
    expected.write_text(json.dumps({
        "archive_membership_verified": False,
        "unsigned_build_release_b64": "",
        "unsigned_staging_inventory_b64": "",
    }))
    result = subprocess.run([sys.executable, str(SCRIPTS / "compare_deb_staging_evidence.py"),
                             str(stage), str(archive), str(expected)],
                            capture_output=True, timeout=10)
    assert result.returncode != 0 and not result.stdout
