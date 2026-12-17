import hashlib
import json
import os
import runpy
import sys
from dataclasses import replace
from pathlib import Path

import pytest

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux staging filesystem checks")

SCRIPT = Path(__file__).resolve().parents[2] / "apps/desktop/scripts/build_installed_inventory.py"
inventory = runpy.run_path(str(SCRIPT))
DOMAIN, ENTRY = inventory["DOMAIN"], inventory["ENTRY"]
Identity, Refused, generate = inventory["Identity"], inventory["Refused"], inventory["generate"]

IO = Identity("1" * 40, "1.0.0", "DataForge_1.0.0_amd64.deb", 41, "2" * 64)
MEMBERS = {ENTRY: "sidecar-executable", "_internal/toy": "runtime-member"}


def sample(root, reverse=False):
    root.mkdir()
    (root / "_internal").mkdir()
    ordered = [ENTRY, "_internal/toy"]
    for name in reversed(ordered) if reverse else ordered:
        (root / name).write_bytes(name.encode())
    (root / ENTRY).chmod(0o700)
    return root


@linux_only
def test_deterministic_relative_complete_inventory(tmp_path):
    a = generate(sample(tmp_path / "a"), IO, MEMBERS)
    b = generate(sample(tmp_path / "b", True), IO, dict(reversed(list(MEMBERS.items()))))
    assert a == b and a.startswith(DOMAIN) and a.endswith(b"\n")
    doc = json.loads(a[len(DOMAIN):])
    assert doc["build_sha"] == IO.build_sha and doc["archive"]["sha256"] == IO.archive_sha
    assert doc["files"] == [
        dict(path=p, role=MEMBERS[p], size=len(p), sha256=hashlib.sha256(p.encode()).hexdigest())
        for p in sorted(MEMBERS)
    ]
    assert str(tmp_path).encode() not in a


@pytest.mark.parametrize("mutation", ["extra", "missing", "symlink", "internal-redirect", "fifo",
                                        "hardlink", "entry-not-executable", "empty-entry", "privileged-entry",
                                        "empty-directory",
                                        "root-symlink"])
@linux_only
def test_refuses_unsafe_or_incomplete_tree(tmp_path, mutation):
    root = sample(tmp_path / "root")
    member = root / "_internal/toy"
    outside = tmp_path / "outside"
    outside.write_bytes(b"not a fixture member")
    if mutation in ("missing", "symlink", "internal-redirect", "fifo", "hardlink"):
        member.unlink()
    if mutation == "extra":
        (root / "extra").touch()
    elif mutation == "symlink":
        member.symlink_to(outside)
    elif mutation == "internal-redirect":
        member.symlink_to(root / ENTRY)
    elif mutation == "fifo":
        os.mkfifo(member)
    elif mutation == "hardlink":
        os.link(outside, member)
    elif mutation == "entry-not-executable":
        (root / ENTRY).chmod(0o600)
    elif mutation == "empty-entry":
        (root / ENTRY).write_bytes(b"")
    elif mutation == "privileged-entry":
        (root / ENTRY).chmod(0o4700)
    elif mutation == "empty-directory":
        (root / "unexpected-inert-directory").mkdir()
    elif mutation == "root-symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(root, target_is_directory=True)
        root = alias
    with pytest.raises(Refused):
        generate(root, IO, MEMBERS)


@pytest.mark.parametrize("extra", ["../outside", "C:/different", "_internal/Toy", "_internal/toy/as-dir", "_internal/@alias"])
@linux_only
def test_refuses_invalid_scope_entries(tmp_path, extra):
    with pytest.raises(Refused):
        generate(sample(tmp_path / "root"), IO, {**MEMBERS, extra: "runtime-member"})


@linux_only
def test_refuses_wrong_declared_archive_identity(tmp_path):
    with pytest.raises(Refused):
        generate(sample(tmp_path / "root"), replace(IO, basename="unrelated.AppImage"), MEMBERS)


def test_runtime_label_accepts_single_interior_spaces():
    name = "_internal/setuptools/Lorem ipsum.txt"
    paths, _ = inventory["_members"]({**MEMBERS, name: "runtime-member"})
    assert tuple(name.split("/")) in paths


@pytest.mark.parametrize("name", [
    "_internal/ Lorem.txt", "_internal/Lorem.txt ", "_internal/Lorem  ipsum.txt",
    "_internal/Lorem\tipsum.txt", "_internal/Lorem\nipsum.txt", "_internal/Lorem.txt\n",
    "_internal/Lorem\u00a0ipsum.txt", "_internal/../Lorem ipsum.txt", "_internal/./a b",
    "_internal//a b", "dataforge sidecar", "other/Lorem ipsum.txt",
])
def test_refuses_invalid_member_whitespace_and_traversal(name):
    with pytest.raises(Refused):
        inventory["_members"]({**MEMBERS, name: "runtime-member"})


@linux_only
def test_generates_inventory_for_runtime_file_with_space(tmp_path):
    root = sample(tmp_path / "root")
    name = "_internal/Lorem ipsum.txt"
    (root / name).write_bytes(b"sample")
    result = generate(root, IO, {**MEMBERS, name: "runtime-member"})
    assert name in [item["path"] for item in json.loads(result[len(DOMAIN):])["files"]]
