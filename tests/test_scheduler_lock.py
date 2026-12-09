import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alfred.scheduler_lock import SchedulerBusy, SchedulerLock


class SchedulerLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.lock_path = Path(str(self.path) + ".scheduler.lock")

    def test_exclusive_and_reusable_without_unlinking(self):
        with SchedulerLock(self.path):
            with self.assertRaises(SchedulerBusy):
                with SchedulerLock(self.path):
                    self.fail("second scheduler entered")
            inode = self.lock_path.stat().st_ino
            self.assertEqual(self.lock_path.stat().st_mode & 0o777, 0o600)
        with SchedulerLock(self.path):
            self.assertEqual(self.lock_path.stat().st_ino, inode)

    def test_database_symlink_uses_same_lock(self):
        self.path.touch()
        alias = self.path.with_name("alias.db")
        alias.symlink_to(self.path)
        with SchedulerLock(self.path):
            with self.assertRaises(SchedulerBusy):
                with SchedulerLock(alias):
                    self.fail("aliased scheduler entered")

    def test_unsafe_lock_paths_rejected(self):
        target = self.path.with_name("target")
        target.write_text("preserve")
        self.lock_path.symlink_to(target)
        with self.assertRaises(OSError):
            with SchedulerLock(self.path):
                self.fail("symlink followed")
        self.assertEqual(target.read_text(), "preserve")
        self.lock_path.unlink()
        os.link(target, self.lock_path)
        with self.assertRaises(OSError):
            with SchedulerLock(self.path):
                self.fail("hard link accepted")
        self.lock_path.unlink()
        os.mkfifo(self.lock_path)
        with self.assertRaises(OSError):
            with SchedulerLock(self.path):
                self.fail("FIFO accepted")

    def test_nested_parent_created_before_store(self):
        database = self.path.parent / "nested" / "state.db"
        with SchedulerLock(database):
            self.assertFalse(database.exists())
            self.assertTrue(Path(str(database) + ".scheduler.lock").is_file())

    def test_exception_releases_lock(self):
        with self.assertRaises(RuntimeError):
            with SchedulerLock(self.path):
                raise RuntimeError("synthetic")
        with SchedulerLock(self.path):
            pass

    def test_cli_refuses_second_scheduler_before_database_or_heartbeat(self):
        heartbeat = self.path.with_name("heartbeat.json")
        env = dict(os.environ, DATABASE_PATH=str(self.path),
                   ALFRED_HEALTH_PATH=str(heartbeat), TRADING_MODE="test",
                   AI_AGENT_ENABLED="false", ALPACA_MONITOR_ENABLED="false",
                   PAPER_EXECUTION_ENABLED="false", AI_MODEL="disabled",
                   CYCLE_INTERVAL_SECONDS="7200")
        with SchedulerLock(self.path):
            result = subprocess.run([sys.executable, "-m", "alfred", "--once"],
                                    env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("scheduler already running", result.stderr.lower())
            self.assertFalse(self.path.exists())
            self.assertFalse(heartbeat.exists())
        result = subprocess.run([sys.executable, "-m", "alfred", "--once"],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.path.exists())

    def test_process_death_releases_lock(self):
        code = ("from alfred.scheduler_lock import SchedulerLock; "
                "from pathlib import Path; import sys, time\n"
                "with SchedulerLock(Path(sys.argv[1])):\n"
                "    print('locked', flush=True); time.sleep(60)\n")
        child = subprocess.Popen([sys.executable, "-c", code, str(self.path)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            import select
            ready, _, _ = select.select([child.stdout], [], [], 10)
            self.assertTrue(ready)
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(SchedulerBusy):
                with SchedulerLock(self.path):
                    self.fail("child lock not held")
        finally:
            child.kill()
            child.communicate(timeout=10)
        with SchedulerLock(self.path):
            pass
