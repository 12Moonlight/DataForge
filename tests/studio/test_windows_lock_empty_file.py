"""Exercise an empty Windows lockfile without writing into its protected range."""
import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dataforge_workbench.state import locks


class WindowsEmptyLockTests(unittest.TestCase):
    def test_contended_lock_checks_lock_instead_of_flushing(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "empty.lock"
        opened = []
        modes = []
        owner = object()  # An independent handle already holds the range past EOF.

        class EmptyFile:
            def __init__(self):
                self.offset = 0
                self.closed = False

            def seek(self, offset, whence=os.SEEK_SET):
                assert offset == 0 and whence in (os.SEEK_SET, os.SEEK_END)
                self.offset = offset

            def tell(self):
                return self.offset

            def write(self, data):
                assert data == b"\x00"
                return len(data)  # The buffered write fails on flush, not here.

            def flush(self):
                raise PermissionError(errno.EACCES, "simulated Windows locked-byte write")

            def fileno(self):
                return self

            def close(self):
                self.closed = True

        real_open = Path.open

        def open_lock(candidate, mode="r", *args, **kwargs):
            if candidate != path:
                return real_open(candidate, mode, *args, **kwargs)
            assert mode == "a+b"
            f = EmptyFile()
            opened.append(f)
            return f

        def locking(file, mode, length):
            nonlocal owner
            assert not file.closed and file.offset == 0 and length == 1
            modes.append(mode)
            if mode == "lock":
                if owner is not None:
                    raise PermissionError(errno.EACCES, "simulated Windows range contention")
                owner = file
            else:
                assert mode == "unlock" and owner is file
                owner = None

        backend = SimpleNamespace(locking=locking, LK_NBLCK="lock", LK_UNLCK="unlock")
        with patch.object(Path, "open", open_lock), patch.multiple(locks, fcntl=None, msvcrt=backend):
            with self.assertRaises(locks.RunLockBusyError):
                locks.LocalFileLock(path).acquire()
            self.assertTrue(opened[0].closed)
            owner = None
            with locks.LocalFileLock(path):
                self.assertIs(owner, opened[1])
            self.assertTrue(opened[1].closed)
            self.assertIsNone(owner)
            self.assertEqual(modes, ["lock", "lock", "unlock"])

    @unittest.skipUnless(sys.platform == "win32", "requires Windows CRT byte-range locks")
    def test_native_empty_lock_is_contended_and_remains_empty(self):
        import msvcrt

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "empty.lock"
        # CRT _locking guards byte zero without extending the empty file. A second
        # handle must report contention, not try to initialize that guarded byte.
        with path.open("w+b") as peer:
            msvcrt.locking(peer.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                self.assertEqual(path.stat().st_size, 0)
                with self.assertRaises(locks.RunLockBusyError):
                    locks.LocalFileLock(path).acquire()
            finally:
                peer.seek(0)
                msvcrt.locking(peer.fileno(), msvcrt.LK_UNLCK, 1)
        with locks.LocalFileLock(path):
            self.assertEqual(path.stat().st_size, 0)
        self.assertEqual(path.stat().st_size, 0)
