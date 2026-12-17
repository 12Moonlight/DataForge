"""Compute an unsigned QA inventory from a controlled Linux staging tree.

Use a stable, operator-approved tree and independently verified archive inputs.
The scan describes the tree held by the opened descriptor, not later pathname
resolution. It is not a coherent snapshot of a tree with concurrent writers.
The archive fields are declarations only. This script neither opens the installer
nor verifies extraction, signatures, the installed tree, or runtime provenance.
Symlink-containing trees are deliberately unsupported, including PyInstaller
bundles that require legitimate internal links. Write output outside the tree.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass

DOMAIN = b"dataforge.desktop.installed-inventory.v1\0"
ENTRY = "dataforge-sidecar"
RESOURCE_ROOT = "dataforge-sidecar/dist/dataforge-sidecar"
ROLE = "pyinstaller-onedir-sidecar"
PLATFORM = "linux/x86_64"
MAX_FILES, MAX_BYTES, MAX_ARCHIVE, MAX_MANIFEST = 2048, 250 << 20, 512 << 20, 1 << 20
if sys.platform == "linux":
    DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC
    FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
else:
    DIR = FILE = 0  # Operations refuse before using these flags.
LABEL = re.compile(r"[A-Za-z0-9_.+-]+")
RUNTIME_LABEL = re.compile(r"[A-Za-z0-9_.+-]+(?: [A-Za-z0-9_.+-]+)*")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    build_sha: str
    version: str
    basename: str
    archive_size: int
    archive_sha: str

    def validate(self):
        if not re.fullmatch(r"[0-9a-f]{40}", self.build_sha):
            raise Refused("invalid declared source commit")
        if not VERSION.fullmatch(self.version):
            raise Refused("invalid declared version")
        if not re.fullmatch(r"DataForge_" + re.escape(self.version)
                            + r"_(?:amd64|x86_64)\.(?:AppImage|deb)", self.basename):
            raise Refused("wrong archive name/platform")
        if (type(self.archive_size) is not int or not 0 < self.archive_size <= MAX_ARCHIVE
                or not re.fullmatch(r"[0-9a-f]{64}", self.archive_sha)):
            raise Refused("invalid declared archive identity")


def _require_linux():
    if sys.platform != "linux":
        raise Refused("inventory staging scan requires Linux")


def _relative(name):
    if type(name) is not str or not name.isascii() or not 0 < len(name) <= 240:
        raise Refused("invalid relative path")
    parts = tuple(name.split("/"))
    label = RUNTIME_LABEL if parts[0] == "_internal" else LABEL
    if any(p in (".", "..") or not label.fullmatch(p) for p in parts):
        raise Refused("invalid/escaping relative path")
    return parts


def _members(approved):
    if (type(approved) is not dict or not 1 <= len(approved) <= MAX_FILES
            or approved.get(ENTRY) != "sidecar-executable"):
        raise Refused("missing/invalid approved member inventory")
    children = {}
    paths, spellings = set(), {}
    for name, role in approved.items():
        parts = _relative(name)
        expected = "sidecar-executable" if name == ENTRY else "runtime-member"
        if role != expected:
            raise Refused("invalid member role")
        paths.add(parts)
        for i in range(1, len(parts) + 1):
            sub = parts[:i]
            lower = tuple(p.lower() for p in sub)
            if spellings.setdefault(lower, sub) != sub:
                raise Refused("ambiguous case alias")
            children.setdefault(sub[:-1], set()).add(sub[-1])
    if any(p in children for p in paths):
        raise Refused("file/directory path collision")
    return paths, children


def _open_root(path):
    raw = os.fspath(path)
    if type(raw) is not str or not raw.startswith("/"):
        raise Refused("staging root must be an explicit absolute path")
    parts = raw[1:].split("/")
    if any(x in ("", ".", "..") or "\0" in x for x in parts):
        raise Refused("untrusted staging root components")
    fd = os.open("/", DIR)
    try:
        for x in parts:
            child = os.open(x, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _stamp(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns)


def _names(fd, expected):
    seen = set()
    with os.scandir(fd) as listing:
        for entry in listing:
            if entry.name not in expected:
                raise Refused("unexpected staging member")
            seen.add(entry.name)
    if seen != expected:
        raise Refused("missing staging member")
    return seen


def generate(root, identity: Identity, approved: dict[str, str]) -> bytes:
    """Read only a controlled staging tree; caller supplied archive data is declarative."""
    _require_linux()
    identity.validate()
    paths, children = _members(approved)
    rows = []
    total = 0

    def walk(fd, prefix, dev):
        nonlocal total
        original = os.fstat(fd)
        if original.st_dev != dev:
            raise Refused("filesystem boundary")
        names = _names(fd, children[prefix])
        for name in sorted(names):
            parts = prefix + (name,)
            old = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if old.st_dev != dev:
                raise Refused("filesystem boundary")
            if parts in children:
                if not stat.S_ISDIR(old.st_mode):
                    raise Refused("directory links/special members disallowed")
                child = os.open(name, DIR, dir_fd=fd)
                try:
                    if _stamp(old) != _stamp(os.fstat(child)):
                        raise Refused("directory changed before open")
                    walk(child, parts, dev)
                    if _stamp(old) != _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)):
                        raise Refused("directory changed during scan")
                finally:
                    os.close(child)
                continue
            if (parts not in paths or not stat.S_ISREG(old.st_mode) or old.st_nlink != 1
                    or old.st_size < 0 or total + old.st_size > MAX_BYTES):
                raise Refused("nonregular, hardlinked or oversized member")
            rel = "/".join(parts)
            if rel == ENTRY and (old.st_size == 0 or not old.st_mode & 0o111
                                 or old.st_mode & (stat.S_ISUID | stat.S_ISGID)):
                raise Refused("sidecar entry must be nonempty, executable and not privileged")
            f = os.open(name, FILE, dir_fd=fd)
            try:
                before = os.fstat(f)
                if _stamp(old) != _stamp(before):
                    raise Refused("member changed before open")
                digest = hashlib.sha256()
                read = 0
                while block := os.read(f, 65536):
                    read += len(block)
                    if read > before.st_size:
                        raise Refused("member grew during scan")
                    digest.update(block)
                after = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (read != before.st_size or _stamp(before) != _stamp(os.fstat(f))
                        or _stamp(before) != _stamp(after)):
                    raise Refused("member changed during scan")
            finally:
                os.close(f)
            total += read
            rows.append(dict(path=rel, role=approved[rel], sha256=digest.hexdigest(), size=read))
        _names(fd, names)
        if _stamp(original) != _stamp(os.fstat(fd)):
            raise Refused("tree changed during scan")

    try:
        fd = _open_root(root)
        try:
            walk(fd, (), os.fstat(fd).st_dev)
        finally:
            os.close(fd)
    except OSError:
        raise Refused("unreadable/changed staging member or root") from None
    record = dict(archive=dict(basename=identity.basename, size=identity.archive_size,
                               sha256=identity.archive_sha), build_sha=identity.build_sha,
                  entry=ENTRY, files=sorted(rows, key=lambda row: row["path"]),
                  platform=PLATFORM, resource_root=RESOURCE_ROOT, role=ROLE, version=identity.version)
    canonical = DOMAIN + json.dumps(record, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
    if len(canonical) > MAX_MANIFEST:
        raise Refused("oversized manifest")
    return canonical


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise Refused("duplicate expectation key")
        result[k] = v
    return result


def main(argv):
    _require_linux()
    if len(argv) != 3:
        raise Refused("usage: build_installed_inventory.py /absolute/staged/sidecar expected.json")
    with os.fdopen(os.open(argv[2], FILE), "rb") as inputs:
        before = os.fstat(inputs.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise Refused("expectations must be a regular file")
        raw = inputs.read(MAX_MANIFEST + 1)
        if _stamp(before) != _stamp(os.fstat(inputs.fileno())):
            raise Refused("expectations changed during read")
    if len(raw) > MAX_MANIFEST:
        raise Refused("oversized expectations")
    data = json.loads(raw, object_pairs_hook=_unique)
    if type(data) is not dict or set(data) != {"archive", "build_sha", "members", "version"}:
        raise Refused("unexpected expectation fields")
    archive = data["archive"]
    if type(archive) is not dict or set(archive) != {"basename", "sha256", "size"}:
        raise Refused("unexpected archive expectation fields")
    identity = Identity(data["build_sha"], data["version"], archive["basename"],
                        archive["size"], archive["sha256"])
    sys.stdout.buffer.write(generate(argv[1], identity, data["members"]))
    print("UNSIGNED COMPUTED INVENTORY: declared archive association; not attestation.", file=sys.stderr)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (OSError, RecursionError, TypeError, ValueError):
        raise SystemExit("inventory refused: invalid declarations or unsafe staging tree")

