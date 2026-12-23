"""Local broker. Verification has no filesystem side effects."""

import hmac
import os
import re
import secrets
import stat
from hashlib import sha256
from pathlib import Path

from .schema_v2 import canonical_bytes


def _key(workspace_root, *, create=False):
    root = Path(workspace_root)
    directory = root / ".secrets"
    path = directory / "paper2exec_broker.key"
    if root.is_symlink() or directory.is_symlink() or path.is_symlink():
        raise ValueError("Unsafe broker path")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(secrets.token_bytes(32).hex().encode())
    if not path.is_file():
        raise ValueError("Missing broker key")
    with os.fdopen(os.open(path, os.O_RDONLY | nofollow), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name == "posix" and info.st_mode & 0o077)
        ):
            raise ValueError("Unsafe broker key")
        raw = stream.read(65)
    if not re.fullmatch(b"[0-9a-f]{64}", raw):
        raise ValueError("Invalid broker key")
    return bytes.fromhex(raw.decode())


def _signature(key, data):
    return {
        "alg": "hmac-sha256",
        "key_id": sha256(key).hexdigest()[:12],
        "mac": hmac.digest(key, canonical_bytes(data), "sha256").hex(),
    }


def sign_broker_receipt(workspace_root, receipt_payload: dict) -> dict:
    data = {
        k: v
        for k, v in receipt_payload.items()
        if k not in ("broker_signature", "broker_signed_at")
    }
    return data | {
        "broker_signature": _signature(_key(workspace_root, create=True), data)
    }


def verify_broker_receipt(workspace_root, receipt_payload: dict) -> bool:
    if not isinstance(receipt_payload, dict):
        return False
    data = receipt_payload.copy()
    sig = data.pop("broker_signature", None)
    if not isinstance(sig, dict) or set(sig) != {"alg", "key_id", "mac"}:
        return False
    try:
        expected = _signature(_key(workspace_root), data)
        return (
            sig["alg"] == expected["alg"]
            and sig["key_id"] == expected["key_id"]
            and hmac.compare_digest(sig["mac"], expected["mac"])
        )
    except (OSError, ValueError, TypeError, RecursionError):
        return False
