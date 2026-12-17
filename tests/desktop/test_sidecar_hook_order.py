"""Synthetic CArchive layout tests; no artifact loading or execution."""
from hashlib import sha256
import importlib
import os
from pathlib import Path
import struct
import sys

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine != "x86_64", reason="Linux x86_64",
)
SCRIPTS = Path(__file__).resolve().parents[2] / "apps/desktop/scripts"
HOOK = "dataforge_first_private_hook"
RUN = "__main__"
BOOT = "pyiboot01_bootstrap"
MODULES = ["struct", "pyimod01_archive", "pyimod02_importers", "pyimod03_ctypes"]
AFTER = ("pyi_rth_pkgutil", "pyi_rth_multiprocessing")
MAGIC = b"MEI\014\013\012\013\016"
COOKIE = struct.Struct("!8sIIII64s")
LAYOUT = "pyi-contents-directory _internal"


@pytest.fixture
def checker(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("check_sidecar_hook_order")


def bundle(
    scripts=(BOOT, HOOK, *AFTER, RUN), *, modules=None,
    options=(LAYOUT,), pyz=True, extra=(), filler=0, machine=62, version=312,
    malformed=None,
) -> bytes:
    """Encode a TOC directly from the upstream layout, with inert test data."""
    modules = [("m", n) for n in MODULES] if modules is None else modules
    entries = [*modules, *(("s", x) for x in scripts), *(("o", x) for x in options)]
    if pyz:
        entries.append(("z", "PYZ.pyz"))
    entries.extend(extra)
    head = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01", 3, machine, 1,
                       0, 0, 0, 0, 64, 0, 0, 0, 0, 0)
    head += b"H" * filler
    data = bytearray()
    toc = bytearray()
    for kind, name in entries:
        name = name.encode("ascii")
        payload = b"" if kind == "o" else b"fixture-not-bytecode"
        width = (18 + len(name) + 1 + 15) & ~15
        toc += struct.pack("!IIIIBc", width, len(data), len(payload), len(payload), 0,
                           kind.encode("ascii"))
        toc += name.ljust(width - 18, b"\x00")
        data += payload
    if malformed:
        malformed(toc)
    tail = COOKIE.pack(MAGIC, len(data) + len(toc) + COOKIE.size,
                       len(data), len(toc), version, b"libpython3.12.so.1.0")
    return head + data + toc + tail


def ready(tmp_path, payload):
    binary = tmp_path / "dataforge-sidecar"
    binary.write_bytes(payload)
    return binary, dict(sha256=sha256(payload).hexdigest(), size=len(payload), expected_hook=HOOK)


def test_returns_order_not_set_or_sorted_file_list(checker, tmp_path):
    expected = (BOOT, HOOK, *reversed(AFTER), RUN)
    binary, inputs = ready(tmp_path, bundle(expected, filler=(128 << 10) - 180))
    assert checker.check_sidecar_hook_order(binary, **inputs) == expected
    assert list(tmp_path.iterdir()) == [binary]


@pytest.mark.parametrize("scripts", [
    (BOOT, *AFTER, RUN),  # actual current stock sequence has no custom hook
    (AFTER[0], BOOT, HOOK, RUN),
    (BOOT, AFTER[0], HOOK, RUN),
    (HOOK, BOOT, RUN),
    (BOOT, HOOK, RUN, AFTER[0]),
    (BOOT, HOOK, HOOK, RUN),
    (BOOT, HOOK, BOOT, RUN),
    (BOOT, HOOK, "app_alien"),
])
def test_refuses_missing_late_early_or_duplicate_script(checker, tmp_path, scripts):
    binary, inputs = ready(tmp_path, bundle(scripts))
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)


@pytest.mark.parametrize("kwargs", [
    {"extra": (("m", "unreviewed_module"),)},  # bootloader imports even TOC modules after scripts
    {"extra": (("M", "unreviewed_package"),)},
    {"modules": [("m", x) for x in reversed(MODULES)]},
    {"modules": [("m", x) for x in MODULES[:-1]]},
    {"extra": (("m", "struct"),)},
    {"extra": (("b", "extractable_native"),)},
    {"extra": (("l", "splash"),)},
    {"extra": (("d", "another-embedded-archive"),)},
    {"options": ()},
    {"options": (LAYOUT, LAYOUT)},
    {"options": ("pyi-contents-directory substituted",)},
    {"options": (LAYOUT, "pyi-python-flag Py_GIL_DISABLED")},
    {"pyz": False},
    {"machine": 183},
    {"version": 311},
])
def test_refuses_other_code_or_nonfixed_envelope(checker, tmp_path, kwargs):
    binary, inputs = ready(tmp_path, bundle(**kwargs))
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)


@pytest.mark.parametrize("header", [
    (0, "!I", 0),           # nonadvancing entry
    (0, "!I", 31),          # unaligned
    (0, "!I", 16 << 20),    # crosses TOC without allocating from the field
    (4, "!I", 1),           # gap/alias
    (8, "!I", 0xffffffff), # data points beyond the held extent
    (12, "!I", 0xffffffff),
    (16, "B", 2),          # compressor flags unknown
    (31, "B", 9),           # hidden nonzero bytes after NUL
])
def test_refuses_malformed_toc_without_reading_any_code(checker, tmp_path, header):
    offset, fmt, changed = header
    binary, inputs = ready(tmp_path, bundle(malformed=lambda toc: struct.pack_into(
        fmt, toc, offset, changed,
    )))
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)


@pytest.mark.parametrize("mutation", [
    lambda blob: blob[:-1], lambda blob: blob + b"overlay",
    lambda blob: blob + blob[-COOKIE.size:],  # no backwards or secondary-cookie search
    lambda blob: b"not-a-sidecar" + blob[-COOKIE.size:],
])
def test_disallows_trailing_or_truncated_alternate_cookie(checker, tmp_path, mutation):
    binary, inputs = ready(tmp_path, mutation(bundle()))
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)


@pytest.mark.parametrize("override", [
    {"size": True}, {"size": 1 << 28}, {"sha256": "0" * 64}, {"sha256": "f" * 64},
    {"expected_hook": BOOT}, {"expected_hook": "another_hook"},
    {"expected_hook": "../outside"}, {"expected_hook": RUN},
])
def test_inferred_or_invalid_independent_pins_refuse(checker, tmp_path, override):
    binary, inputs = ready(tmp_path, bundle())
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **(inputs | override))


def test_rejects_symlink_and_hardlink_aliases(checker, tmp_path):
    binary, inputs = ready(tmp_path, bundle())
    source = tmp_path / "source"
    binary.rename(source)
    binary.symlink_to(source)
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)
    binary.unlink()
    os.link(source, binary)
    with pytest.raises(checker.Refused):
        checker.check_sidecar_hook_order(binary, **inputs)


def test_bytes_parsed_have_to_be_the_same_bytes_hash_verified(checker, tmp_path, monkeypatch):
    binary, inputs = ready(tmp_path, bundle())
    real_pread = os.pread
    first_read = True

    def after_initial_cookie(fd, n, offset):
        nonlocal first_read
        pulled = real_pread(fd, n, offset)
        if first_read:
            first_read = False
            assert offset == inputs["size"] - COOKIE.size
            with binary.open("r+b") as target:
                target.seek(40)
                target.write(b"\x01")
        return pulled

    monkeypatch.setattr(checker.os, "pread", after_initial_cookie)
    with pytest.raises(checker.Refused, match="does not match|do not match"):
        checker.check_sidecar_hook_order(binary, **inputs)
