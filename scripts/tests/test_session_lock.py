import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from combine_videos import combine_session
from session_layout import organize_session
from session_lock import SessionBusyError, session_lock


class SessionLockTests(unittest.TestCase):
    def test_same_thread_can_nest_and_other_threads_fail_without_mutations(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "session.json"
            manifest.write_text('{"finished":"test", "videos":[]}')
            errors = []

            def export():
                try:
                    combine_session(root)
                except Exception as exc:
                    errors.append(exc)

            with session_lock(root):
                with session_lock(root):
                    self.assertIsNone(combine_session(root))
                worker = threading.Thread(target=export)
                worker.start()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], SessionBusyError)
            self.assertIsNone(combine_session(root))
            self.assertEqual(json.loads(manifest.read_text()), {"finished": "test", "videos": []})

    def test_process_exit_releases_lock_and_organized_paths_share_one_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "raw").mkdir()
            (root / "raw/session.json").write_text('{"finished":"test", "videos":[]}')
            # The child exits through an exception, exercising OS cleanup too.
            code = (
                "import sys; from session_lock import session_lock; "
                "lock = session_lock(sys.argv[1]); lock.__enter__(); "
                "print('locked', flush=True); sys.stdin.readline(); "
                "raise RuntimeError('injected exporter failure')"
            )
            process = subprocess.Popen([sys.executable, "-u", "-c", code, str(root / "raw")],
                cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(SessionBusyError, "Session is busy"):
                    combine_session(root)
                with tempfile.TemporaryDirectory() as independent:
                    with session_lock(independent):
                        pass
                process.communicate("exit\n", timeout=5)
                self.assertNotEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)
            self.assertIsNone(combine_session(root))
            self.assertFalse((root / "raw/.session.lock").exists())
            self.assertTrue((root / ".session.lock").exists())

    def test_organizing_keeps_the_locked_inode_and_exception_allows_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "session.json").write_text('{"finished":"test"}')
            with self.assertRaisesRegex(ValueError, "injected"):
                with session_lock(root):
                    before = (root / ".session.lock").stat().st_ino
                    organize_session(root)
                    self.assertEqual((root / ".session.lock").stat().st_ino, before)
                    raise ValueError("injected")
            with session_lock(root / "raw"):
                self.assertFalse((root / "raw/.session.lock").exists())


if __name__ == "__main__":
    unittest.main()
