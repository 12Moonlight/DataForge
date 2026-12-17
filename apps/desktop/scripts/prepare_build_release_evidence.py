"""Offline preparation of two unsigned release payloads for separate review.

Inputs must come from independently approved build metadata and a controlled
staging tree. This verifies the named archive's actual bytes against that pin
and separately inventories staging. It does not extract the archive, verify
membership, sign anything, or establish installed/runtime authority.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import sys
from contextlib import contextmanager

import build_installed_inventory as staging

DOMAIN = b"dataforge.desktop.build-release.v1\0"
REPOSITORY = "rikkurea-boop/DataForge"
REPOSITORY_ID = "1477549279"
CHANNEL = "stable"
MAX_EXPECTATIONS = staging.MAX_MANIFEST


@contextmanager
def _held_regular(path, *, limit, basename=None):
    """Keep the nofollow original and a read FD to the same checked inode."""
    raw = os.fspath(path)
    if type(raw) is not str or not raw.startswith("/") or "\0" in raw:
        raise staging.Refused("expected a controlled absolute input path")
    parent, name = raw.rsplit("/", 1)
    if not name or name in (".", "..") or (basename is not None and name != basename):
        raise staging.Refused("wrong input basename")
    root = staging._open_root(parent)
    try:
        pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
        try:
            original = os.fstat(pin)
            stamp = staging._stamp(original)
            if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
                raise staging.Refused("input must be a single-link regular file")
            if not 0 < original.st_size <= limit:
                raise staging.Refused("input exceeds size bound")
            # Open only the held regular inode. In particular, a pathname
            # swap between fstat and read cannot replace it with a device.
            opened = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                if staging._stamp(os.fstat(opened)) != stamp:
                    raise staging.Refused("input descriptor changed before read")
                yield opened, original.st_size
                if (staging._stamp(os.fstat(opened)) != stamp
                        or staging._stamp(os.stat(name, dir_fd=root, follow_symlinks=False)) != stamp):
                    raise staging.Refused("input changed during preparation")
            finally:
                os.close(opened)
        finally:
            os.close(pin)
    finally:
        os.close(root)


def _hash_exact(fd, length):
    digest = hashlib.sha256()
    read = 0
    while read < length:
        block = os.read(fd, min(length - read, 65536))
        if not block:
            raise staging.Refused("archive shrank")
        read += len(block)
        digest.update(block)
    if os.read(fd, 1):
        raise staging.Refused("archive grew")
    return digest.hexdigest()


def prepare(root, archive_path, identity: staging.Identity, members):
    """Return exact unsigned assertion/inventory bytes; no output on refusal."""
    staging._require_linux()
    identity.validate()
    with _held_regular(archive_path, limit=staging.MAX_ARCHIVE, basename=identity.basename) as (fd, size):
        if size != identity.archive_size or _hash_exact(fd, size) != identity.archive_sha:
            raise staging.Refused("archive bytes do not match the independently supplied pin")
        # Keep the archive custody across the staging scan. That scan uses
        # exactly the same previously checked pin, not metadata from staging.
        inventory = staging.generate(root, identity, members)
        payload = dict(
            archive=dict(basename=identity.basename, sha256=identity.archive_sha, size=size),
            build_sha=identity.build_sha, channel=CHANNEL, platform=staging.PLATFORM,
            source_repository=REPOSITORY, source_repository_id=REPOSITORY_ID,
            version=identity.version,
        )
        assertion = DOMAIN + json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
    return assertion, inventory


def _expectations(path):
    with _held_regular(path, limit=MAX_EXPECTATIONS) as (fd, size):
        with os.fdopen(os.dup(fd), "rb") as data:
            raw = data.read(size + 1)
        if len(raw) != size:
            raise staging.Refused("expectations changed length")
    data = json.loads(raw, object_pairs_hook=staging._unique)
    if type(data) is not dict or set(data) != {"archive", "build_sha", "members", "version"}:
        raise staging.Refused("unexpected expectation fields")
    archive = data["archive"]
    if type(archive) is not dict or set(archive) != {"basename", "sha256", "size"}:
        raise staging.Refused("unexpected archive expectation fields")
    return staging.Identity(data["build_sha"], data["version"], archive["basename"],
                            archive["size"], archive["sha256"]), data["members"]


def main(argv):
    staging._require_linux()
    if len(argv) != 4:
        raise staging.Refused(
            "usage: prepare_build_release_evidence.py /absolute/staged/sidecar /absolute/archive /absolute/expected.json"
        )
    pin, members = _expectations(argv[3])
    assertion, inventory = prepare(argv[1], argv[2], pin, members)
    envelope = dict(
        archive_membership_verified=False,
        unsigned_build_release_b64=base64.b64encode(assertion).decode("ascii"),
        unsigned_staging_inventory_b64=base64.b64encode(inventory).decode("ascii"),
    )
    print(json.dumps(envelope, sort_keys=True, separators=(",", ":")))
    print("UNSIGNED: archive bytes match the supplied pin; staging membership in the archive is not verified.",
          file=sys.stderr)


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (OSError, RecursionError, TypeError, ValueError) as error:
        raise SystemExit(f"release evidence refused ({type(error).__name__})") from None
