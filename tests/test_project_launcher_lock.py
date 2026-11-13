"""Windows launcher exclusivity without reading an already locked byte."""
import ctypes
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


RUNTIME = Path(__file__).resolve().parents[1] / "templates/project-cli-kit/chat/session-runtime"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(os.name == "nt", "Windows byte-range lock regression")
class ProjectLauncherLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.control = self.base / "control"
        self.runtime = self.control / "runtime/remote-sessions/fixture"
        self.runtime.mkdir(parents=True)
        self.lock = self.runtime / "launcher.lock"
        registry = load_module("lock_fixture_registry", RUNTIME / "remote_registry.py")
        stderr = load_module("lock_fixture_filter", RUNTIME / "stderr_filter.py")
        with patch.dict(sys.modules, {"remote_registry": registry, "stderr_filter": stderr}):
            self.launcher = load_module("lock_fixture_launcher", RUNTIME / "session_launcher.py")
        self.argv = ["project_launcher.py", "--project", "fixture",
                     "--control-root", str(self.control)]

    def test_empty_file_can_be_locked_without_initialization_and_released(self):
        with self.lock.open("a+b") as first:
            self.assertTrue(self.launcher.acquire_launcher_lock(first))
            self.assertEqual(self.lock.stat().st_size, 0)
            with self.lock.open("a+b") as second:
                self.assertFalse(self.launcher.acquire_launcher_lock(second))
        with self.lock.open("a+b") as third:
            self.assertTrue(self.launcher.acquire_launcher_lock(third))
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_real_legacy_process_lock_reports_already_open_without_new_worker(self):
        self.lock.write_bytes(b"0")
        history = self.root / "context.bin"
        history.write_bytes(b"existing project context")
        holder_code = (
            "import msvcrt,sys\n"
            "with open(sys.argv[1], 'a+b') as guard:\n"
            " guard.seek(0)\n"
            " msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)\n"
            " print('locked', flush=True)\n"
            " sys.stdin.readline()\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", holder_code, str(self.lock)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            stderr = io.StringIO()
            with patch.object(self.launcher, "ROOTS", {"fixture": self.root}), \
                    patch.object(sys, "argv", self.argv), patch.object(sys, "stderr", stderr), \
                    patch.object(self.launcher, "run") as run, \
                    patch.object(self.launcher.subprocess, "Popen") as popen:
                self.assertEqual(self.launcher.main(), 0)
                run.assert_not_called()
                popen.assert_not_called()
            self.assertIn("already open", stderr.getvalue())
            self.assertNotIn("Permission denied", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            self.assertIsNone(holder.poll())
            self.assertEqual(history.read_bytes(), b"existing project context")
        finally:
            holder.communicate("\n", timeout=10)
        self.assertEqual(holder.returncode, 0)
        self.assertEqual(self.lock.read_bytes(), b"0")
        with self.lock.open("a+b") as guard:
            self.assertTrue(self.launcher.acquire_launcher_lock(guard))

    def test_actual_access_error_is_not_reported_as_an_existing_terminal(self):
        original_open = Path.open

        def open_with_denied_lock(path, *args, **kwargs):
            if path == self.lock:
                raise PermissionError(13, "fixture permission denied", str(path))
            return original_open(path, *args, **kwargs)

        stderr = io.StringIO()
        with patch.object(self.launcher, "ROOTS", {"fixture": self.root}), \
                patch.object(sys, "argv", self.argv), patch.object(sys, "stderr", stderr), \
                patch.object(Path, "open", open_with_denied_lock), \
                patch.object(self.launcher, "run") as run:
            self.assertEqual(self.launcher.main(), 2)
            run.assert_not_called()
        self.assertIn("fixture permission denied", stderr.getvalue())
        self.assertNotIn("already open", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_native_access_denied_is_raised_instead_of_treated_as_contention(self):
        kernel = SimpleNamespace(LockFileEx=lambda *args: False)
        with self.lock.open("a+b") as guard, \
                patch.object(ctypes, "WinDLL", return_value=kernel), \
                patch.object(ctypes, "get_last_error", return_value=5):
            with self.assertRaises(OSError) as error:
                self.launcher.acquire_launcher_lock(guard)
        self.assertEqual(error.exception.winerror, 5)


if __name__ == "__main__":
    unittest.main()
