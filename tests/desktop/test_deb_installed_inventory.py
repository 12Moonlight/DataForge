import gzip
import hashlib
import importlib
import io
import json
import stat
import sys
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux held archive reader")
SCRIPTS = Path(__file__).resolve().parents[2] / "apps/desktop/scripts"


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("read_deb_installed_inventory")


ROOT = "usr/lib/DataForge/dataforge-sidecar/dist/dataforge-sidecar"
ENTRY = "dataforge-sidecar"
LONG = "_internal/" + "long-resource-" + "a" * 78 + ".bin"


def record(name, type=tarfile.REGTYPE, payload=b"bytes"):
    meta = tarfile.TarInfo(name)
    meta.type, meta.size, meta.mode = type, len(payload), 0o755
    return meta, payload


def shaped():
    paths = ROOT.split("/")
    dirs = ["/".join(paths[:idx]) for idx in range(1, 1 + len(paths))]
    dirs += [ROOT + "/_internal", "usr/bin"]
    return [record(d, tarfile.DIRTYPE, b"") for d in dirs] + [
        record(ROOT + "/" + ENTRY, payload=b"not an executable program"),
        record(ROOT + "/" + LONG, payload=b"the long member's exact bytes"),
        record("usr/bin/dataforge", payload=b"not part of sidecar inventory"),
    ]


def tar(records, fmt=tarfile.GNU_FORMAT):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=fmt) as builder:
        for member, data in records:
            builder.addfile(member, io.BytesIO(data))
    return output.getvalue()


def ar(*entries):
    body = b"!<arch>\n"
    for name, data in entries:
        header = f"{name+'/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode()
        assert len(header) == 60
        body += header + data + (b"\n" if len(data) % 2 else b"")
    return body


def build(tmp_path, reader, *, records=None, packed=None, fmt=tarfile.GNU_FORMAT, extra=()):
    if packed is None:
        packed = gzip.compress(tar(shaped() if records is None else records, fmt), mtime=0)
    package = ar(("debian-binary", b"2.0\n"), ("control.tar.gz", b"opaque"), ("data.tar.gz", packed), *extra)
    path = tmp_path / "DataForge_1.1.0_amd64.deb"
    path.write_bytes(package)
    pin = reader.inventory.Identity("a" * 40, "1.1.0", path.name, len(package),
                                    hashlib.sha256(package).hexdigest())
    return path, pin, {ENTRY: "sidecar-executable", LONG: "runtime-member"}


def test_pinned_actual_gnu_tar_members_are_canonical_and_exclude_outside_payload(tmp_path, reader):
    path, pin, approved = build(tmp_path, reader)
    output = reader.read_inventory(path, pin, approved)
    assert output.startswith(reader.inventory.DOMAIN)
    body = json.loads(output[len(reader.inventory.DOMAIN):])
    assert body["resource_root"] == reader.inventory.RESOURCE_ROOT
    assert body["archive"]["sha256"] == pin.archive_sha
    assert [row["path"] for row in body["files"]] == sorted([ENTRY, LONG])
    actual = {row["path"]: row["sha256"] for row in body["files"]}
    assert actual == {
        ENTRY: hashlib.sha256(b"not an executable program").hexdigest(),
        LONG: hashlib.sha256(b"the long member's exact bytes").hexdigest(),
    }
    assert output == reader.read_inventory(path, pin, dict(reversed(list(approved.items()))))
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("kind", ["duplicate", "escape", "symlink", "fifo", "hardlink", "extra", "missing", "case-alias",
                                  "bad-mode", "pax"])
def test_refuses_noncanonical_or_incomplete_data_members(tmp_path, reader, kind):
    records, fmt = shaped(), tarfile.GNU_FORMAT
    name = ROOT + "/" + ENTRY
    if kind == "duplicate":
        records.append(record("./" + name))
    elif kind == "case-alias":
        records.append(record(ROOT + "/" + ENTRY.upper()))
    elif kind == "escape":
        records.append(record(ROOT + "/../outside"))
    elif kind == "extra":
        records.append(record(ROOT + "/extra"))
    elif kind == "missing":
        records = [(m, b) for m, b in records if m.name != name]
    elif kind == "bad-mode":
        next(m for m, _ in records if m.name == name).mode |= stat.S_ISUID
    elif kind == "pax":
        fmt = tarfile.PAX_FORMAT
    else:
        type = {"symlink": tarfile.SYMTYPE, "fifo": tarfile.FIFOTYPE, "hardlink": tarfile.LNKTYPE}[kind]
        records.append(record(ROOT + "/added", type, b""))
    with pytest.raises(reader.inventory.Refused):
        reader.read_inventory(*build(tmp_path, reader, records=records, fmt=fmt))


@pytest.mark.parametrize("kind", ["truncated", "concat", "extra-ar", "tar-tail", "budget"])
def test_refuses_truncated_trailing_or_over_budget_compression(tmp_path, reader, monkeypatch, kind):
    uncompressed = tar(shaped())
    packed, extra = gzip.compress(uncompressed, mtime=0), ()
    if kind == "truncated":
        packed = packed[:-6]
    elif kind == "concat":
        packed += gzip.compress(b"bytes", mtime=0)
    elif kind == "extra-ar":
        extra = (("extra", b"opaque"),)
    elif kind == "tar-tail":
        packed = gzip.compress(uncompressed + b"not zero", mtime=0)
    else:
        monkeypatch.setattr(reader, "MAX_TAR", 3 * reader.BLOCK)
    with pytest.raises(reader.inventory.Refused):
        reader.read_inventory(*build(tmp_path, reader, packed=packed, extra=extra))


def test_bad_archive_bytes_never_enter_parser(tmp_path, reader, monkeypatch):
    path, pin, approved = build(tmp_path, reader)
    package = path.read_bytes()
    path.write_bytes(package[:40] + bytes([package[40] ^ 1]) + package[41:])
    monkeypatch.setattr(reader, "_scan", lambda *args: pytest.fail("bad bytes reached parser"))
    with pytest.raises(reader.inventory.Refused, match="digest mismatch"):
        reader.read_inventory(path, pin, approved)


def test_archive_path_symlink_is_refused_before_any_reads(tmp_path, reader, monkeypatch):
    path, pin, approved = build(tmp_path, reader)
    other = path.rename(tmp_path / "source")
    path.symlink_to(other)
    monkeypatch.setattr(reader, "_scan", lambda *args: pytest.fail("linked archive reached parser"))
    with pytest.raises(reader.inventory.Refused, match="type or size"):
        reader.read_inventory(path, pin, approved)


def test_hash_of_bytes_actually_parsed_rejects_same_size_control_change(tmp_path, reader, monkeypatch):
    path, pin, approved = build(tmp_path, reader)
    scan = reader._scan

    # Capture the contract so the test fails at the second digest, after
    # proving the changed bytes still form the supported structural profile.
    def change_and_scan(source, names):
        package = path.read_bytes()
        offset = package.index(b"opaque")
        with path.open("r+b") as handle:
            handle.seek(offset)
            handle.write(b"O")
        assert path.stat().st_size == len(package)
        rows = scan(source, names)
        assert rows
        return rows

    monkeypatch.setattr(reader, "_scan", change_and_scan)
    with pytest.raises(reader.inventory.Refused, match="bytes read by the parser changed"):
        reader.read_inventory(path, pin, approved)
