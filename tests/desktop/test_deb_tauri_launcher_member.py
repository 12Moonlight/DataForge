"""Optional archived launcher readback; no real artifact, execution or authority."""
from dataclasses import replace
import hashlib
import importlib
import os
import stat
import sys
import tarfile

import pytest

from test_deb_installed_inventory import ENTRY, ROOT, SCRIPTS, build, record, shaped

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux held archive reader")
LAUNCHER = "usr/bin/dataforge-desktop"
# ELF identification/header fields only; the rest is deliberately not runnable.
ELF_PREFIX = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00"
MEMBER = ELF_PREFIX + b"synthetic launch member, never a program"


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("read_deb_installed_inventory")


def test_archive_launcher_bound_to_same_pin_only_and_sidecar_bytes_unchanged(tmp_path, reader):
    package, pin, approved = build(tmp_path, reader, records=shaped() + [record(LAUNCHER, payload=MEMBER)])
    before = reader.read_inventory(package, pin, approved)
    launcher = reader.read_tauri_launcher_member(package, pin, approved)
    assert launcher.archive_pin is pin
    assert (launcher.path, launcher.size, launcher.sha256) == (
        LAUNCHER, len(MEMBER), hashlib.sha256(MEMBER).hexdigest(),
    )
    assert reader.read_inventory(package, pin, approved) == before
    assert LAUNCHER.encode() not in before
    assert list(tmp_path.iterdir()) == [package]


@pytest.mark.parametrize("case", [
    "missing", "wrong-name", "duplicate", "case-alias", "dir", "symlink", "hardlink", "wrong-arch",
    "bad-format", "short", "nonexecutable", "setid", "writable",
])
def test_ambiguous_or_unapproved_launcher_cannot_produce_member(tmp_path, reader, case):
    records = shaped()
    item, data = record(LAUNCHER, payload=MEMBER)
    if case == "wrong-name":
        item.name = "usr/bin/DataForge-Desktop"
    elif case == "duplicate":
        records.append(record("./" + LAUNCHER, payload=MEMBER))
    elif case == "case-alias":
        records.append(record("usr/bin/DATAFORGE-DESKTOP", payload=MEMBER))
    elif case in ("dir", "symlink", "hardlink"):
        item.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE,
                     "hardlink": tarfile.LNKTYPE}[case]
        item.size, data = 0, b""
    elif case == "wrong-arch":
        data = MEMBER[:18] + b"\xb7\x00" + MEMBER[20:]  # AArch64.
    elif case == "bad-format":
        data = b"invalid" + MEMBER[7:]
    elif case == "short":
        data = MEMBER[:5]
        item.size = len(data)
    elif case == "nonexecutable":
        item.mode = 0o644
    elif case == "setid":
        item.mode |= stat.S_ISUID
    elif case == "writable":
        item.mode |= stat.S_IWOTH
    if case != "missing":
        records.append((item, data))
    with pytest.raises(reader.inventory.Refused):
        reader.read_tauri_launcher_member(*build(tmp_path, reader, records=records))


def test_member_requires_original_approved_sidecar_inventory(tmp_path, reader):
    records = [(m, data) for m, data in shaped() if m.name != f"{ROOT}/{ENTRY}"]
    package, pin, approved = build(tmp_path, reader, records=records + [record(LAUNCHER, payload=MEMBER)])
    with pytest.raises(reader.inventory.Refused, match="incomplete approved"):
        reader.read_tauri_launcher_member(package, pin, approved)


def test_no_approval_like_pins_and_no_scan_on_bad_archive_digest(tmp_path, reader, monkeypatch):
    package, pin, approved = build(tmp_path, reader, records=shaped() + [record(LAUNCHER, payload=MEMBER)])
    monkeypatch.setattr(reader, "_scan", lambda *a, **kw: pytest.fail("unverified archive reached scanner"))
    with pytest.raises(reader.inventory.Refused, match="archive pin"):
        reader.read_tauri_launcher_member(package, None, approved)
    with pytest.raises(reader.inventory.Refused, match="digest mismatch"):
        reader.read_tauri_launcher_member(package, replace(pin, archive_sha="0" * 64), approved)


def test_actual_launcher_scan_bytes_must_still_match_full_archive_pin(tmp_path, reader, monkeypatch):
    package, pin, approved = build(tmp_path, reader, records=shaped() + [record(LAUNCHER, payload=MEMBER)])
    # Change only the otherwise ignored synthetic control member between
    # the first and second full reads. Scanner format and launcher are intact.
    marker = package.read_bytes().index(b"opaque")
    scan = reader._scan

    def changed(source, names, **mode):
        with package.open("r+b") as alternate:
            assert os.pwrite(alternate.fileno(), b"O", marker) == 1
        return scan(source, names, **mode)

    monkeypatch.setattr(reader, "_scan", changed)
    with pytest.raises(reader.inventory.Refused, match="bytes read by the parser changed"):
        reader.read_tauri_launcher_member(package, pin, approved)
