"""Read-only Linux x64 Tauri Debian sidecar membership evidence.

This restricted reader accepts the Tauri 2.12.1 gzip/GNU-tar envelope; it
never extracts entries to disk, interprets maintainer scripts, signs, or
claims that these archive members are installed or trusted at runtime.

Container: Debian deb(5); layout: Tauri CLI 2.12.1 Debian bundler's
copy_resource_files/create_tar_from_dir + DataForge tauri.conf.json.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tarfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass

import build_installed_inventory as inventory

ROOT = tuple(("usr/lib/DataForge/" + inventory.RESOURCE_ROOT).split("/"))
TAURI_MEMBER = ("usr", "bin", "dataforge-desktop")
MAX_TAURI_MEMBER = 256 << 20
ELF_IDENTITY_BYTES = 20
BLOCK = 512
CHUNK = 65536
MAX_TAR = 384 << 20
MAX_CONTROL = 16 << 20
MAX_ENTRIES = 8192
MAX_DEPTH = 32
MAX_TAIL = 10 << 10
MAX_NAME = 320
AR_NAMES = (b"debian-binary", b"control.tar.gz", b"data.tar.gz")
GNU_LONG = b"L"
ORDINARY = (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)


@dataclass(frozen=True)
class ArchivedTauriLauncher:
    """Byte observation tied to a supplied archive pin, never installed authority."""
    archive_pin: inventory.Identity
    path: str
    size: int
    sha256: str


def refuse(reason):
    raise inventory.Refused(reason)


@contextmanager
def _held_archive(path, pin):
    raw = os.fspath(path)
    if type(raw) is not str or not raw.startswith("/") or "\0" in raw:
        refuse("archive path must be controlled and absolute")
    parent, name = raw.rsplit("/", 1)
    if name != pin.basename or not name.endswith(".deb"):
        refuse("unexpected Debian archive basename")
    root = inventory._open_root(parent)
    try:
        fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
        try:
            old = os.fstat(fd)
            stamp = inventory._stamp(old)
            if not stat.S_ISREG(old.st_mode) or old.st_nlink != 1 or old.st_size != pin.archive_size:
                refuse("archive type or size does not match the pin")
            readable = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                if inventory._stamp(os.fstat(readable)) != stamp:
                    refuse("changed archive descriptor")
                yield readable
                picked = os.stat(name, dir_fd=root, follow_symlinks=False)
                if (inventory._stamp(os.fstat(readable)) != stamp
                        or inventory._stamp(picked) != stamp):
                    refuse("archive changed while read")
            finally:
                os.close(readable)
        finally:
            os.close(fd)
    finally:
        os.close(root)


class _Bytes:
    """Positional reads through one held FD; hash every byte actually parsed."""

    def __init__(self, fd, size):
        self.fd, self.size, self.pos = fd, size, 0
        self.digest = hashlib.sha256()

    def exact(self, n):
        if not 0 <= n <= CHUNK or self.pos + n > self.size:
            refuse("overlong ar extent")
        out = bytearray()
        while len(out) < n:
            part = os.pread(self.fd, n - len(out), self.pos)
            if not part:
                refuse("truncated archive")
            self.pos += len(part)
            self.digest.update(part)
            out.extend(part)
        return bytes(out)

    def skip(self, n):
        while n:
            count = min(n, CHUNK)
            self.exact(count)
            n -= count


class _Gzip:
    """Exactly one gzip stream; no unbounded or concatenated member handling."""

    def __init__(self, stream, remaining):
        self.input, self.remaining = stream, remaining
        self.codec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self.pending, self.total = b"", 0

    def read(self, n, *, exact=True):
        out = bytearray()
        while len(out) < n and not self.codec.eof:
            if not self.pending:
                if not self.remaining:
                    refuse("truncated gzip member")
                count = min(self.remaining, CHUNK)
                self.pending = self.input.exact(count)
                self.remaining -= count
            out.extend(self.codec.decompress(self.pending, n - len(out)))
            self.pending = self.codec.unconsumed_tail
        self.total += len(out)
        if self.total > MAX_TAR:
            refuse("uncompressed tar size exceeds limit")
        if self.codec.eof and (self.codec.unused_data or self.pending or self.remaining):
            refuse("trailing gzip input")
        if exact and len(out) != n:
            refuse("truncated tar extent")
        return bytes(out)

    def content(self, size, *, digest=None):
        while size:
            n = min(size, CHUNK)
            part = self.read(n)
            if digest is not None:
                digest.update(part)
            size -= n

    def zeros(self, count):
        if any(self.read(count)):
            refuse("unexpected tar padding")

    def finish(self):
        self.zeros(BLOCK)  # The first zero header has already been read.
        tail = self.read(MAX_TAIL + 1, exact=False)
        if len(tail) > MAX_TAIL or len(tail) % BLOCK or any(tail) or not self.codec.eof:
            refuse("extra records or invalid tar terminator")


def _entry_name(name, directory):
    if name.startswith("./"):
        name = name[2:]
    if directory and name.endswith("/"):
        name = name[:-1]
    if not name.isascii() or not 0 < len(name) <= MAX_NAME:
        refuse("invalid tar path length or encoding")
    parts = tuple(name.split("/"))
    if len(parts) > MAX_DEPTH + len(ROOT) or any(
        part in ("", ".", "..") or not inventory.LABEL.fullmatch(part) for part in parts
    ):
        refuse("invalid tar path")
    return parts


def _tauri_member(stream, header, directory):
    if (directory or not ELF_IDENTITY_BYTES <= header.size <= MAX_TAURI_MEMBER
            or header.mode & 0o7022 or not header.mode & 0o111):
        refuse("invalid archived Tauri launcher type, mode or size")
    ident = stream.read(ELF_IDENTITY_BYTES)
    if (ident[:7] != b"\x7fELF\x02\x01\x01"
            or int.from_bytes(ident[16:18], "little") not in (2, 3)
            or int.from_bytes(ident[18:20], "little") != 62):
        refuse("archived Tauri launcher is not Linux x86_64 ELF")
    digest = hashlib.sha256(ident)
    stream.content(header.size - ELF_IDENTITY_BYTES, digest=digest)
    return (header.size, digest.hexdigest())


def _tar_scan(stream, approved, *, include_tauri=False):
    expected_files, children = inventory._members(approved)
    expected_dirs = set(children)
    nodes, folded, rows = {}, set(), {}
    pending, scoped_size, headers = None, 0, 0
    launcher = None
    while True:
        block = stream.read(BLOCK)
        if block == bytes(BLOCK):
            if pending is not None:
                refuse("orphan GNU long name")
            stream.finish()
            break
        headers += 1
        if headers > MAX_ENTRIES:
            refuse("too many tar headers")
        if block[257:265] not in (tarfile.GNU_MAGIC, tarfile.POSIX_MAGIC):
            refuse("unsupported tar header format")
        try:
            header = tarfile.TarInfo.frombuf(block, "ascii", "strict")
        except (tarfile.HeaderError, UnicodeError) as error:
            raise inventory.Refused("invalid tar header") from error
        if header.type == GNU_LONG:
            if (pending is not None or header.name != "././@LongLink"
                    or not 2 <= header.size <= MAX_NAME + 1):
                refuse("invalid GNU long name")
            raw = stream.read(header.size)
            if not raw.endswith(b"\0") or b"\0" in raw[:-1]:
                refuse("invalid GNU long path terminator")
            pending = raw[:-1].decode("ascii")
            stream.zeros((-header.size) % BLOCK)
            continue
        if (header.type not in ORDINARY or header.linkname
                or not 0 <= header.size <= MAX_TAR or not 0 <= header.mode <= 0o7777):
            refuse("links, special files or unsupported tar metadata")
        directory = header.type == tarfile.DIRTYPE
        if directory and header.size:
            refuse("directory has a data extent")
        parts = _entry_name(header.name if pending is None else pending, directory)
        pending = None
        lower = tuple(part.lower() for part in parts)
        if lower in folded:
            refuse("duplicate or case-aliased tar path")
        folded.add(lower)
        nodes[parts] = directory
        if parts[:len(ROOT)] == ROOT:
            rel = parts[len(ROOT):]
            if len(rel) > MAX_DEPTH or header.mode & 0o7022:
                refuse("sidecar mode or path depth outside the installed-tree policy")
            if directory:
                if rel not in expected_dirs:
                    refuse("unapproved sidecar directory")
            else:
                if rel not in expected_files or len("/".join(rel)) > 240:
                    refuse("unapproved sidecar file")
                name = "/".join(rel)
                role = approved[name]
                if name == inventory.ENTRY and (not header.size or not header.mode & 0o111):
                    refuse("entry must be a nonempty executable")
                scoped_size += header.size
                if scoped_size > inventory.MAX_BYTES:
                    refuse("sidecar bytes exceed limit")
                digest = hashlib.sha256()
                stream.content(header.size, digest=digest)
                rows[rel] = dict(path=name, role=role, size=header.size, sha256=digest.hexdigest())
        elif include_tauri and parts == TAURI_MEMBER:
            launcher = _tauri_member(stream, header, directory)
        else:
            stream.content(header.size)
        stream.zeros((-header.size) % BLOCK)
    if any(not nodes.get(parts[:-1], False) for parts in nodes if len(parts) > 1):
        refuse("missing parent or file/directory collision")
    if (set(rows) != expected_files
            or any(not nodes.get(ROOT + rel, False) for rel in expected_dirs)):
        refuse("incomplete approved sidecar subtree")
    rows = sorted(rows.values(), key=lambda row: row["path"])
    if include_tauri:
        if launcher is None:
            refuse("missing exact archived Tauri launcher member")
        return (rows, launcher)
    return rows


def _scan(source, approved, *, include_tauri=False):
    if source.exact(8) != b"!<arch>\n":
        refuse("invalid Debian ar signature")
    rows = None
    for name in AR_NAMES:
        header = source.exact(60)
        member = header[:16].rstrip(b" ")
        # Normal short-name ar form, with at most one trailing slash.
        digits = header[48:58].rstrip(b" ")
        numeric = (header[16:28], header[28:34], header[34:40])
        if (member not in (name, name + b"/") or header[58:] != b"`\n"
                or not re.fullmatch(rb"[0-9]{1,10}", digits)
                or any(not re.fullmatch(rb"[0-9]+", part.rstrip(b" ")) for part in numeric)
                or not re.fullmatch(rb"[0-7]+", header[40:48].rstrip(b" "))):
            refuse("unsupported Debian ar header/order")
        size = int(digits)
        if not 0 < size <= source.size - source.pos:
            refuse("invalid ar member length")
        if name == b"debian-binary":
            if size != 4 or source.exact(4) != b"2.0\n":
                refuse("unsupported Debian package version")
        elif name == b"control.tar.gz":
            if size > MAX_CONTROL:
                refuse("control member exceeds limit")
            source.skip(size)  # Opaque; no extraction or script handling.
        else:
            if include_tauri:
                rows = _tar_scan(_Gzip(source, size), approved, include_tauri=True)
            else:
                rows = _tar_scan(_Gzip(source, size), approved)
        if size % 2 and source.exact(1) != b"\n":
            refuse("invalid ar alignment padding")
    if source.pos != source.size:
        refuse("additional Debian ar members")
    return rows


def _read_pinned_archive(path, pin, approved, *, include_tauri=False):
    inventory._require_linux()
    pin.validate()
    inventory._members(approved)
    with _held_archive(path, pin) as fd:
        outer = _Bytes(fd, pin.archive_size)
        outer.skip(pin.archive_size)
        if outer.digest.hexdigest() != pin.archive_sha:
            refuse("archive digest mismatch")
        readback = _Bytes(fd, pin.archive_size)
        if include_tauri:
            rows = _scan(readback, approved, include_tauri=True)
        else:
            rows = _scan(readback, approved)
        if readback.digest.hexdigest() != pin.archive_sha:
            refuse("archive bytes read by the parser changed")
    return rows


def read_inventory(path, pin: inventory.Identity, approved):
    """Read an independently pinned archive; return unsigned member bytes."""
    rows = _read_pinned_archive(path, pin, approved)
    body = dict(
        archive=dict(basename=pin.basename, sha256=pin.archive_sha, size=pin.archive_size),
        build_sha=pin.build_sha, entry=inventory.ENTRY, files=rows,
        platform=inventory.PLATFORM, resource_root=inventory.RESOURCE_ROOT,
        role=inventory.ROLE, version=pin.version,
    )
    payload = inventory.DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":"),
                                            ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
    if len(payload) > inventory.MAX_MANIFEST:
        refuse("compiled inventory is oversized")
    return payload


def read_tauri_launcher_member(path, pin: inventory.Identity, approved) -> ArchivedTauriLauncher:
    """Observe the fixed archived launcher, with the same sidecar and archive checks.

    Only a separately authenticated pin establishes archive provenance. This
    function does not sign, verify a signature, install, or enroll a process.
    """
    if type(pin) is not inventory.Identity:
        refuse("exact independent archive pin required")
    _, (size, sha256) = _read_pinned_archive(path, pin, approved, include_tauri=True)
    return ArchivedTauriLauncher(pin, "/".join(TAURI_MEMBER), size, sha256)


if __name__ == "__main__":
    # This tool is imported by offline release review tooling. It deliberately
    # has no command that can install/extract or sign an archive.
    raise SystemExit("read-only library; call read_inventory with independently supplied build metadata")
