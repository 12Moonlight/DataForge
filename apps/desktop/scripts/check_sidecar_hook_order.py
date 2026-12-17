"""Bounded, byte-only script-order check for a pinned Linux x64 sidecar.

This recognizes the embedded onedir CArchive layout of the approved fixed
PyInstaller 6.22.3 recipe. Callers must independently pin the executable bytes
and intended hook name. The result is not discovery of a trusted hook, a build
signature, observed runtime order, or authority to give a child any endpoint.
No archive content is imported, uncompressed, unmarshalled or executed.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
import sys

from build_installed_inventory import Refused
from prepare_build_release_evidence import _held_regular

_ENTRY = "dataforge-sidecar"
_MAIN = "__main__"
_BOOTSTRAP = "pyiboot01_bootstrap"
_MODULES = ("struct", "pyimod01_archive", "pyimod02_importers", "pyimod03_ctypes")
_PYZ = "PYZ.pyz"
_LAYOUT = "pyi-contents-directory _internal"
_PYTHON_LIBS = (b"libpython3.12.so.1.0", b"libpython3.12.so")
_MAGIC = b"MEI\x0c\x0b\x0a\x0b\x0e"
_ELF = struct.Struct("<16sHHIQQQIHHHHHH")
_COOKIE = struct.Struct("!8sIIII64s")
_TOC_ENTRY = struct.Struct("!IIIIBc")
_SCRIPT_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9-]{0,95}")
_HASH = re.compile(r"[0-9a-f]{64}")
_MAX_FILE = 250 << 20
_MAX_TOC = 1 << 20
_MAX_ENTRIES = 2048
_ALIGN = 16
_CHUNK = 128 << 10


def _zero_padded(raw: bytes) -> bytes:
    text, nul, padding = raw.partition(b"\0")
    if not text or not nul or any(padding):
        raise Refused("CArchive string is not zero-terminated and padded")
    return text


def _toc_location(tail: bytes, size: int) -> tuple[int, int, int]:
    if len(tail) != _COOKIE.size:
        raise Refused("missing terminal CArchive cookie")
    magic, length, offset, width, python, library = _COOKIE.unpack(tail)
    if (magic != _MAGIC or python != 312 or _zero_padded(library) not in _PYTHON_LIBS
            or length != offset + width + _COOKIE.size
            or not 0 < width <= _MAX_TOC or width % _ALIGN
            or offset <= 0 or length > size - _ELF.size):
        raise Refused("not the bounded embedded Linux Python 3.12 CArchive")
    start = size - length + offset
    return start, width, offset


def _elf_x64(header: bytes) -> None:
    ident, kind, machine, version, _, _, _, _, width, *_ = _ELF.unpack(header)
    if (ident[:7] != b"\x7fELF\x02\x01\x01" or kind not in (2, 3)
            or machine != 62 or version != 1 or width != _ELF.size):
        raise Refused("sidecar is not a Linux x86_64 ELF layout")


def _read_pinned_toc(fd: int, size: int, expected_sha256: str) -> tuple[bytes, int]:
    cookie_position = size - _COOKIE.size
    initial_cookie = os.pread(fd, _COOKIE.size, cookie_position)
    toc_start, toc_size, data_size = _toc_location(initial_cookie, size)
    digest = hashlib.sha256()
    head, toc, tail = bytearray(), bytearray(), bytearray()
    pos = 0
    while pos < size:
        chunk = os.pread(fd, min(_CHUNK, size - pos), pos)
        if not chunk:
            raise Refused("sidecar shrank during held read")
        digest.update(chunk)
        end = pos + len(chunk)
        if pos < _ELF.size:
            head.extend(chunk[:_ELF.size - pos])
        if pos < cookie_position and end > toc_start:
            toc.extend(chunk[max(0, toc_start - pos):cookie_position - pos])
        if end > cookie_position:
            tail.extend(chunk[max(0, cookie_position - pos):])
        pos = end
    if (len(toc) != toc_size or bytes(tail) != initial_cookie
            or digest.hexdigest() != expected_sha256 or os.pread(fd, 1, size)):
        raise Refused("held sidecar bytes do not match the independent pin")
    _elf_x64(head)
    return bytes(toc), data_size


def _ordered_scripts(toc: bytes, data_size: int, hook: str) -> tuple[str, ...]:
    modules, scripts, seen = [], [], set()
    pos = extent = 0
    layout = pyz = False
    while pos < len(toc):
        if len(seen) >= _MAX_ENTRIES or len(toc) - pos < _TOC_ENTRY.size:
            raise Refused("CArchive TOC entry limit or truncation")
        entry_len, offset, length, raw_size, compressed, kind = _TOC_ENTRY.unpack_from(toc, pos)
        if (entry_len < 2 * _ALIGN or entry_len % _ALIGN or entry_len > len(toc) - pos
                or entry_len > 128 or compressed not in (0, 1)
                or offset != extent or length > data_size - extent
                or raw_size > _MAX_FILE or not compressed and length != raw_size):
            raise Refused("invalid or overlapping CArchive TOC entry")
        field = toc[pos + _TOC_ENTRY.size:pos + entry_len]
        name_bytes = _zero_padded(field)
        # The fixed writer uses the smallest 16-byte aligned name field.
        if len(field) - len(name_bytes) > _ALIGN:
            raise Refused("noncanonical CArchive entry padding")
        try:
            name = name_bytes.decode("ascii")
        except UnicodeError:
            raise Refused("non-ASCII CArchive entry") from None
        if name in seen:
            raise Refused("duplicate CArchive entry")
        seen.add(name)
        if kind == b"o":
            if name != _LAYOUT or layout or length or raw_size or compressed:
                raise Refused("not the fixed onedir runtime options")
            layout = True
        elif kind == b"z":
            if name != _PYZ or pyz or compressed or length == 0:
                raise Refused("not the fixed embedded PYZ entry")
            pyz = True
        elif kind in (b"m", b"s"):
            if not _SCRIPT_NAME.fullmatch(name) or not length or not raw_size:
                raise Refused("invalid CArchive module/script name or extent")
            (modules if kind == b"m" else scripts).append(name)
        else:
            # Includes alternate Python-package bootstrap entries ('M'),
            # extractable onefile content, splash and external dependencies.
            raise Refused("unsupported CArchive startup entry type")
        extent += length
        pos += entry_len

    if extent != data_size or not layout or not pyz or tuple(modules) != _MODULES:
        raise Refused("unexpected onedir data or pre-script bootstrap modules")
    if len(scripts) < 3 or scripts[:2] != [_BOOTSTRAP, hook] or scripts[-1] != _MAIN:
        raise Refused("fixed hook is not the first script after bootstrap")
    return tuple(scripts)


def check_sidecar_hook_order(path, *, sha256: str, size: int, expected_hook: str) -> tuple[str, ...]:
    """Return script order for the exact pinned executable, or refuse silently."""
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise Refused("offline CArchive check requires Linux x86_64")
    if (type(sha256) is not str or not _HASH.fullmatch(sha256) or sha256 == "0" * 64
            or type(size) is not int or not _ELF.size + _COOKIE.size < size <= _MAX_FILE
            or type(expected_hook) is not str or not _SCRIPT_NAME.fullmatch(expected_hook)
            or expected_hook in (*_MODULES, _BOOTSTRAP, _MAIN)):
        raise Refused("missing independent executable or hook pin")
    try:
        with _held_regular(path, limit=_MAX_FILE, basename=_ENTRY) as (fd, actual):
            if size != actual:
                raise Refused("held sidecar size does not match the pin")
            toc, data_size = _read_pinned_toc(fd, size, sha256)
            return _ordered_scripts(toc, data_size, expected_hook)
    except (OSError, TypeError, struct.error):
        raise Refused("could not read the pinned CArchive") from None
