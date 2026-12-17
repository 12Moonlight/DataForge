"""Linux stock guard control only: two interpreters, fake worker and probes."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

_STAMP = (1, 2, 3, 4, 5)


def _guard_child(gate):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from dataforge_workbench.local_serving_v11 import entrypoint as guard

    # Keep _main, _watch, _reap and both control pipes real. Only the child
    # owns these patches. The synthetic worker cannot spawn or contact a server.
    worker = Mock(pid=42, args=["fixture"], returncode=0)
    worker.poll.return_value = None

    def wait(timeout):
        worker.terminate.assert_called_once_with()
        os.write(2, b"W")  # Quit or EOF has been consumed. Still inside _reap.
        if not select.select([gate], [], [], 8)[0] or os.read(gate, 1) != b"R":
            raise RuntimeError("reap barrier failed")
        return 0

    worker.wait.side_effect = wait
    fields = [b"(fixture) " + b"1 " * 19 + b"7", b"/fixture", b"fixture\0"]
    with patch.object(guard, "_stage", return_value={}), \
         patch.object(guard, "fingerprint", return_value=(_STAMP, guard.PLAN.model_sha256)), \
         patch.object(guard.subprocess, "Popen", return_value=worker), \
         patch.object(Path, "read_bytes", side_effect=fields), \
         patch.object(guard, "_listener", return_value=8), \
         patch.object(guard, "_probe", return_value=((1,), _STAMP)), \
         patch.object(guard, "_properties", return_value={"template_sha256": "fixture"}), \
         patch.object(guard, "mapped", return_value=["fixture"]), \
         patch.object(guard, "refused", return_value=True) as refusal:
        guard._main()
        worker.wait.assert_called_once_with(timeout=3)
        worker.kill.assert_not_called()
        refusal.assert_called_once_with(12345)


@unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64", "Linux x86_64")
class GuardControlTests(unittest.TestCase):
    def _case(self, action):
        from dataforge_workbench.local_serving_v11.desktop_lifecycle import _Supervisor

        owner = _Supervisor(self.fail)
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", 0) as release, \
             tempfile.TemporaryDirectory() as tmp, \
             subprocess.Popen(
                 [sys.executable, "-I", "-B", "-S", "-Werror", str(Path(__file__).resolve()),
                  "--guard-child", str(reader.fileno())],
                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 pass_fds=(reader.fileno(),), cwd=tmp, env={"LC_ALL": "C", "TMPDIR": tmp},
             ) as process:
            reader.close()
            try:
                owner.writer = process.stdin
                request = ["/fixture"] * 3 + [_STAMP, 12345]
                owner.writer.write(json.dumps(request).encode("ascii") + b"\n")
                owner.writer.flush()
                self.assertTrue(select.select([process.stdout], [], [], 8)[0])
                loaded = json.loads(os.read(process.stdout.fileno(), 8192))
                self.assertEqual(loaded[:3], [42, 7, 8])
                if action == "eof":
                    owner.close()
                else:
                    self.assertTrue(owner.request_stop())
                self.assertTrue(select.select([process.stderr], [], [], 8)[0])
                self.assertEqual(os.read(process.stderr.fileno(), 1), b"W")
                if action == "lost_during_reap":
                    owner.close()
                self.assertFalse(select.select([process.stdout], [], [], 0)[0])
                release.write(b"R")
                # communicate() would close the sole writer even for valid Quit.
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertEqual(process.stdout.read(64), b"stopped\n" if action == "quit" else b"")
            finally:
                owner.close()
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)

    def test_explicit_quit_acks_after_reap(self):
        self._case("quit")

    def test_eof_without_quit_only_reaps(self):
        self._case("eof")

    def test_writer_lost_after_quit_before_reap_suppresses_ack(self):
        self._case("lost_during_reap")


if __name__ == "__main__" and sys.argv[1:2] == ["--guard-child"]:
    _guard_child(int(sys.argv[2]))
