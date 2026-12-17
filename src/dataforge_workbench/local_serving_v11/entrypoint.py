"""Review entry point and isolated stock worker supervisor."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

if __name__ == "__main__":
    # The only launch path is a new isolated interpreter running this pinned file.
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
            and stat.S_ISFIFO(os.fstat(0).st_mode) and stat.S_ISFIFO(os.fstat(1).st_mode)):
        raise SystemExit(2)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "dataforge_workbench.local_serving_v11"

import asyncio
import errno
import hashlib
import http.client
import json
import re
import secrets
import select
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass

from .owner import (
    Authority,
    Binding,
    LinuxHost,
    Owner,
    Plan,
    Receipt,
    Unavailable,
    _probe,
    _stamp,
)
from .server import LocalServer

# Entrypoint
# Opt-in Linux CPU chat review, not a launcher or a run authorization.
#
# The trusted runner owns the pre-existing worker, immutable ticket/commit pins
# and independent load/idle evidence. No environment, CLI or fallback backend.
# A normal terminal proof is not a native cancellation-applied proof.

REVIEW_BASE = "0b1c671700224edc86bb77911c7f93d2fbd3e252"
# Public upstream Git revision for HuggingFaceTB/SmolLM2-135M-Instruct.
SMOLLM_UPSTREAM_REVISION = "12fd25f77366fa6b3b4b768ec3050bf629380bac"


def review_plan(*, config_sha256: str) -> Plan:
    """Static pins. The caller must independently approve the expected config
    digest and verify observed effective settings; there is no example default.
    """
    plan = Plan(
        model_sha256="2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d",
        model_bytes=105454432,
        template_sha256="872be49dbb638044ad01b60388f48d469ff2980e5f0dccdc22ec907db54d0788",
        template_bytes=368,
        tokenizer_source=SMOLLM_UPSTREAM_REVISION,
        revision="f0a2b81d63eb57be0e90e82e327e03a7fc66a7dc",
        quant="Q4_K_M",
        runtime_build="b13171",
        runtime_commit="88405c1afe4557e6e90e078650d94d61a3a568aa",
        archive_sha256="9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b",
        manifest_members=19,
        manifest_sha256="c2efd9d9bd47074b2bcb328c6a033039950905617c65a86547c8f3c16e1096e8",
        executable_sha256="cadf98b72412985bf5504a512f158d7e422a14db81c07c1d14e0b55b8de81527",
        config_sha256=config_sha256,
        platform="linux", arch="x86_64", adapter="none", backend="cpu",
        context=512, threads=2, slots=1, gpu_layers=0, bind="127.0.0.1", offline=True,
    )
    if (type(config_sha256) is not str or not re.fullmatch("[0-9a-f]{64}", config_sha256)
            or config_sha256 in {"0" * 64, plan.model_sha256, plan.template_sha256,
                                plan.archive_sha256, plan.manifest_sha256, plan.executable_sha256}):
        raise Unavailable()
    return plan


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class ReviewSession:
    """Runner-only object. Issue a separate transient key for each client."""

    owner: Owner
    _server: LocalServer

    @property
    def base_url(self) -> str | None:
        return self._server.base_url

    @property
    def model_id(self) -> str | None:
        current = self.owner.discover()
        return current[0] if current else None

    def issue_key(self) -> str:
        return self._server.issue_key()

    def revoke(self, token: str) -> bool:
        return self._server.revoke(token)

    def copy_connection_profile(self, write_text):
        """Copy one profile to a trusted local sink; return only its revoke handle."""
        return self._server.copy_connection_profile(write_text)

    def revoke_connection_profile(self, ticket) -> bool:
        return self._server.revoke_connection_profile(ticket)

    async def stop_http(self) -> bool:
        """HTTP only. Application Quit is a separate explicit owner operation."""
        return await self._server.stop()


async def open_review(*, binding: Binding, receipt: Receipt, authority: Authority,
                      config_sha256: str, enable_http: bool = False) -> ReviewSession:
    """Call once on the trusted host loop for an exclusively assigned load.

    Host authority and receipt never come from the client or an HTTP header.
    Keep the loop alive through stop_http(), even when a waiter is cancelled.
    """
    if (enable_http is not True or type(binding) is not Binding or type(receipt) is not Receipt
            or authority is None):
        raise Unavailable()
    plan = review_plan(config_sha256=config_sha256)
    try:
        host = await LinuxHost.prepare(binding, plan, receipt, authority)
        owner = Owner(binding, plan, host)
        expected = ("df-" + plan.model_sha256, receipt.loaded_at)
        if owner.discover() != expected:
            raise Unavailable()
        if type(host) is LinuxHost:
            host._bind_review_owner(owner)
    except Exception:
        raise Unavailable() from None

    server = LocalServer(owner)
    try:
        await server.start()
        if (owner.discover() != expected
                or server.base_url == f"http://127.0.0.1:{receipt.port}/v1"):
            raise Unavailable()
        return ReviewSession(owner, server)
    except asyncio.CancelledError:
        await server.stop()
        raise
    except Exception:
        if not await server.stop():
            raise RuntimeError("HTTP cleanup unconfirmed") from None
        raise Unavailable() from None


# Stock guard
# Private stock supervisor. The retained worker parent outlives the app's pipe.
#
# Source-tree Linux pilot only. It owns the worker, not the app transport. No
# user command, generation, public API, diagnostic fallback, or persistent key.

LOOPBACK = "127.0.0.1"
ALIAS = "qa-smol"
DEFAULTS = "8bb0b4ae1d4c949db63264e5c1bd560a5af33dbf4ca36978bfe2ed2cc7316911"
FLAGS = ("--offline", "--no-webui", "--no-slots", "--no-mmproj", "--parallel", "1",
         "--ctx-size", "512", "--threads", "2", "--n-gpu-layers", "0",
         "--host", LOOPBACK, "--alias", ALIAS, "--verbosity", "4", "--log-colors", "off")


def digest(value):
    data = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


CONFIG = digest({"profile": "desktop-linux-stock-load-only-v1", "flags": FLAGS,
                 "defaults": DEFAULTS, "auth": "private-memfd", "admission": False})
PLAN = review_plan(config_sha256=CONFIG)


def check(value):
    if not value:
        raise Unavailable()


def fingerprint(path, size=None):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        stamp = _stamp(os.fstat(f.fileno()))
        check(stamp[2] == size if size is not None else 0 < stamp[2] <= 512 * 1024**2)
        sha = hashlib.file_digest(f, "sha256").hexdigest()
        check(_stamp(os.fstat(f.fileno())) == stamp == _stamp(path.lstat()))
        return stamp, sha


def _stage(runtime, archive, folder):
    # Never execute a path out of the caller's mutable directory. Hash the
    # actual private copies before exec, including every loadable sibling.
    archive_digest = fingerprint(archive)[1]
    check(archive_digest == PLAN.archive_sha256)
    members = {}
    total = 0
    for original in runtime.iterdir():
        check(len(members) < PLAN.manifest_members)
        target = folder / original.name
        with os.fdopen(os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            size = _stamp(os.fstat(source.fileno()))[2]
            total += size
            check(0 < size and total <= 128 * 1024**2)
            with target.open("xb") as dest:
                for _ in range((size + 65535) // 65536):
                    chunk = source.read(min(size, 65536))
                    check(chunk)
                    dest.write(chunk)
                    size -= len(chunk)
                check(not size and not source.read(1))
        members[original.name] = fingerprint(target)[1]
    check(len(members) == PLAN.manifest_members and digest(members) == PLAN.manifest_sha256)
    check(members["llama-server"] == PLAN.executable_sha256)
    (folder / "llama-server").chmod(0o500)
    return dict(archive_sha256=archive_digest, manifest_members=len(members),
                manifest_sha256=digest(members), executable_sha256=members["llama-server"])


def _listener(proc, port):
    target = f"0100007F:{port:04X}"
    listeners = [int(row[9]) for line in (proc / "net/tcp").read_text().splitlines()[1:]
                 if (row := line.split())[1] == target and row[3] == "0A"]
    if not listeners:
        return None
    check(len(listeners) == 1 and listeners[0] > 0)
    return listeners[0]


def mapped(proc, runtime, model):
    found = set()
    for line in (proc / "maps").read_text().splitlines():
        data = line.split(None, 5)
        if len(data) != 6 or not data[5].startswith("/"):
            continue
        path = Path(data[5])
        if path.parent != runtime and path != model:
            check(not path.name.startswith(("libllama", "libggml", "libmtmd"))
                  and ".gguf" not in path.name.lower())
            continue
        major, minor = (int(n, 16) for n in data[3].split(":"))
        check((os.makedev(major, minor), int(data[4])) == _stamp(path.lstat())[:2])
        found.add(path)
    check({model, runtime / "llama-server", runtime / "libllama-server-impl.so"} <= found)
    check(any(p.name.startswith("libggml-cpu-") for p in found))
    return sorted(p.name for p in found if p != model)


def _properties(receipt, pins, key):
    conn = http.client.HTTPConnection(LOOPBACK, receipt.port, timeout=1)
    try:
        conn.connect()
        # Verify the reverse tuple belongs to this exact worker BEFORE sending
        # even a private read-only request. No redirects or environment proxies.
        deadline = time.monotonic() + 1
        port = conn.sock.getsockname()[1]
        while _probe(receipt, PLAN, pins, port) != pins:
            check(time.monotonic() < deadline)
            time.sleep(.01)
        conn.request("GET", "/props", headers={"Authorization": "Bearer " + key, "Connection": "close"})
        response = conn.getresponse()
        if response.status == 503:
            return False
        body = response.read(131073)
        check(response.status == 200 and len(body) <= 131072)
        obj = json.loads(body)
        template = obj["chat_template"].encode("utf-8")
        check(obj["is_sleeping"] is False and obj["endpoint_slots"] is False and obj["ui"] is False
              and obj["model_alias"] == ALIAS and obj["model_path"] == receipt.model_path
              and type(obj["total_slots"]) is int and obj["total_slots"] == PLAN.slots
              and digest(obj["default_generation_settings"]) == DEFAULTS
              and len(template) == PLAN.template_bytes
              and hashlib.sha256(template).hexdigest() == PLAN.template_sha256)
        return dict(template_sha256=hashlib.sha256(template).hexdigest(),
                    template_bytes=len(template), slots=obj["total_slots"],
                    context=obj["default_generation_settings"]["n_ctx"])
    finally:
        conn.close()


def _watch(child, folder, model, expected_stamp, key, port, facts):
    proc = Path("/proc") / str(child.pid)
    birth = int((proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[19])
    deadline = time.monotonic() + 15
    while not select.select([0], [], [], .05)[0]:
        check(time.monotonic() < deadline and child.poll() is None)
        inode = _listener(proc, port)
        # A listener can appear while the model is still being opened.
        # Do not send a request until the mapped file can be independently pinned.
        if inode is None or os.fsencode(model) not in (proc / "maps").read_bytes():
            continue
        receipt = Receipt(child.pid, birth, port, inode, str(model), ALIAS, "", 0, 1)
        pins = _probe(receipt, PLAN)
        check(pins is not None and pins[1] == expected_stamp)
        observed = _properties(receipt, pins, key)
        if not observed:
            continue
        members = mapped(proc, folder, model)
        check(_probe(receipt, PLAN, pins) == pins and time.monotonic() < deadline)
        if select.select([0], [], [], 0)[0]:
            return False
        check((proc / "cmdline").read_bytes() == b"".join(os.fsencode(a) + b"\0" for a in child.args))
        # Build/revision/quant are the exact-pinned-byte crosswalk, not names
        # inferred from caller paths. Configuration comes from this launch.
        facts.update(observed, runtime_build="b13171", runtime_commit=PLAN.runtime_commit,
                     revision=PLAN.revision, tokenizer_source=PLAN.tokenizer_source, quant=PLAN.quant,
                     config_sha256=CONFIG, platform=sys.platform, arch=os.uname().machine,
                     adapter="none", backend="cpu", threads=2, gpu_layers=0,
                     bind=LOOPBACK, offline=True)
        check(time.monotonic() < deadline)
        print(json.dumps([child.pid, birth, inode, str(folder), members, facts]), flush=True)
        # No dependence on the renderer polling or the original asyncio loop.
        deadline = time.monotonic() + 60
        while True:
            requested = bool(select.select([0], [], [], .25)[0])
            if requested and os.read(0, 1) != b"Q":
                return False  # EOF or malformed control: cleanup only.
            # A Quit that wins select must not skip the final live-identity
            # check or extend the idle deadline while that check runs.
            check(child.poll() is None and time.monotonic() < deadline)
            check(_probe(receipt, PLAN, pins) == pins and mapped(proc, folder, model) == members)
            if requested:
                check(child.poll() is None and time.monotonic() < deadline)
                return True
    return False


def refused(port):
    with socket.socket() as probe:
        probe.settimeout(.3)
        return probe.connect_ex((LOOPBACK, port)) == errno.ECONNREFUSED


def _reap(child, port):
    expected = child.poll() is None
    if expected:
        child.terminate()
    try:
        child.wait(timeout=3)
    except subprocess.TimeoutExpired:
        expected = False
        child.kill()
        child.wait(timeout=2)
    # A never-opened listener cannot be proved closed merely by connecting
    # to the originally reserved port. Only a previously verified load's
    # port can contribute to a positive shutdown receipt.
    return expected and child.returncode == 0 and port is not None and refused(port)


def _main():
    check(sys.platform == "linux" and os.uname().machine == "x86_64")
    # Startup and EOF share one anonymous pipe; only the launcher holds a writer.
    request = sys.stdin.buffer.readline(16385)
    check(request.endswith(b"\n") and len(request) <= 16384)
    runtime, archive, path, stamp, port = json.loads(request)
    check(type(port) is int and 1024 <= port <= 65535)
    model = Path(path)
    check(all(Path(p).is_absolute() for p in (runtime, archive, path)))
    with tempfile.TemporaryDirectory(prefix="df-stock-") as private:
        folder = Path(private)
        facts = _stage(Path(runtime), Path(archive), folder)
        actual, sha = fingerprint(model, PLAN.model_bytes)
        check(actual == tuple(stamp) and sha == PLAN.model_sha256)
        facts.update(model_sha256=sha, model_bytes=actual[2])
        if select.select([0], [], [], 0)[0]:
            return
        key = secrets.token_hex(32)
        child = None
        requested = False
        try:
            with os.fdopen(os.memfd_create("df-stock"), "w+b") as keyfile:
                keyfile.write((key + "\n").encode("ascii"))
                keyfile.seek(0)
                fd = keyfile.fileno()
                command = [str(folder / "llama-server"), "--model", str(model), *FLAGS,
                           "--port", str(port), "--api-key-file", f"/proc/self/fd/{fd}"]
                child = subprocess.Popen(command, pass_fds=(fd,), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         cwd=folder, env={"HOME": private, "TMPDIR": private,
                                                          "LD_LIBRARY_PATH": private, "LC_ALL": "C"})
            requested = _watch(child, folder, model, tuple(stamp), key, port, facts)
        finally:
            if child is not None:
                # _watch adds template facts only after the listener and
                # mapped process have passed the full readiness probe.
                closed = _reap(child, port if "template_sha256" in facts else None)
    if requested and closed and not select.select([0], [], [], 0)[0]:
        print("stopped", flush=True)


if __name__ == "__main__":
    try:
        _main()
    except Exception:
        raise SystemExit(1) from None
