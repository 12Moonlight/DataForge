import base64
import hashlib
import importlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux held regular-file checks")
SCRIPTS = Path(__file__).resolve().parents[2] / "apps/desktop/scripts"


@pytest.fixture
def prep(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("prepare_build_release_evidence")


@pytest.fixture
def inputs(tmp_path, prep):
    archive = tmp_path / "DataForge_1.0.0_amd64.deb"
    archive.write_bytes(b"sterile archive test bytes")
    pin = prep.staging.Identity("1" * 40, "1.0.0", archive.name, archive.stat().st_size,
                                hashlib.sha256(archive.read_bytes()).hexdigest())
    root = tmp_path / "stage"
    root.mkdir()
    member = root / prep.staging.ENTRY
    member.write_bytes(b"not an executable program")
    member.chmod(0o700)
    return root, archive, pin, {member.name: "sidecar-executable"}


def test_exact_domains_and_canonical_archive_pin_without_membership_claim(prep, inputs):
    root, archive, pin, members = inputs
    assertion, inventory = prep.prepare(*inputs)
    assert assertion.startswith(b"dataforge.desktop.build-release.v1\x00") and assertion.endswith(b"\n")
    fields = json.loads(assertion[len(prep.DOMAIN):])
    assert fields == {
        "archive": {"basename": pin.basename, "sha256": pin.archive_sha, "size": pin.archive_size},
        "build_sha": pin.build_sha, "channel": "stable", "platform": "linux/x86_64",
        "source_repository": "rikkurea-boop/DataForge", "source_repository_id": "1477549279",
        "version": pin.version,
    }
    assert inventory == prep.staging.generate(root, pin, members)
    assert fields["archive"] == json.loads(inventory[len(prep.staging.DOMAIN):])["archive"]
    assert prep.prepare(*inputs) == (assertion, inventory)
    assert str(archive.parent).encode() not in assertion


@pytest.mark.parametrize("kind", ["bytes", "size", "chooser-name", "symlink", "fifo", "hardlink"])
def test_refuses_unsafe_or_mismatched_archive_before_staging(monkeypatch, tmp_path, prep, inputs, kind):
    root, archive, pin, members = inputs
    if kind == "bytes":
        archive.write_bytes(b"x" * pin.archive_size)
    elif kind == "size":
        pin = replace(pin, archive_size=pin.archive_size + 1)
    elif kind == "chooser-name":
        archive = archive.rename(tmp_path / "other.deb")
    else:
        target = archive.rename(tmp_path / "target")
        if kind == "symlink":
            archive.symlink_to(target)
        elif kind == "fifo":
            os.mkfifo(archive)
        else:
            os.link(target, archive)
    monkeypatch.setattr(prep.staging, "generate", lambda *args: pytest.fail("staging reached"))
    with pytest.raises(prep.staging.Refused):
        prep.prepare(root, archive, pin, members)


def test_equal_bytes_replacement_during_staging_refuses(monkeypatch, tmp_path, prep, inputs):
    _, archive, _, _ = inputs
    regenerate = prep.staging.generate

    def swap(*args):
        manifest = regenerate(*args)
        archived = archive.rename(tmp_path / "old.deb")
        archive.write_bytes(archived.read_bytes())
        return manifest

    monkeypatch.setattr(prep.staging, "generate", swap)
    with pytest.raises(prep.staging.Refused, match="changed"):
        prep.prepare(*inputs)


def test_cli_returns_only_explicitly_unsigned_envelope_and_never_signs(tmp_path, prep, inputs):
    root, archive, pin, members = inputs
    expected = tmp_path / "expected.json"
    expected.write_text(json.dumps({
        "archive": dict(basename=pin.basename, size=pin.archive_size, sha256=pin.archive_sha),
        "build_sha": pin.build_sha, "version": pin.version, "members": members,
    }))
    command = [sys.executable, str(SCRIPTS / "prepare_build_release_evidence.py"),
               str(root), str(archive), str(expected)]
    proc = subprocess.run(command, capture_output=True, check=True, timeout=10)
    assert b"UNSIGNED" in proc.stderr
    emitted = json.loads(proc.stdout)
    assert set(emitted) == {"archive_membership_verified", "unsigned_build_release_b64",
                            "unsigned_staging_inventory_b64"}
    assert emitted["archive_membership_verified"] is False
    assert tuple(base64.b64decode(emitted[k], validate=True) for k in (
        "unsigned_build_release_b64", "unsigned_staging_inventory_b64")) == prep.prepare(*inputs)
    expected.write_text('{"archive":{},"archive":{},"build_sha":0,"members":{},"version":0}')
    denied = subprocess.run(command, capture_output=True, timeout=10)
    assert denied.returncode != 0 and not denied.stdout
