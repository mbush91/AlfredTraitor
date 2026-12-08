import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from alfred.health import Heartbeat, healthy, wait_until


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "health.json"
        self.clock = Mock(return_value=1000.0)
        self.heartbeat = Heartbeat(self.path, clock=self.clock)

    def test_missing_and_invalid_files_are_unhealthy(self):
        self.assertFalse(healthy(self.path, now=1000))
        for value in ("{", "[]", '{"phase":"idle","at":NaN,"pid":1}',
                      '{"phase":"idle","at":1000,"pid":true}'):
            self.path.write_text(value)
            self.assertFalse(healthy(self.path, now=1000))

    def test_idle_and_busy_have_separate_deadlines(self):
        self.heartbeat.mark("idle")
        self.assertTrue(healthy(self.path, now=1089))
        self.assertFalse(healthy(self.path, now=1091))
        self.heartbeat.mark("busy")
        self.assertTrue(healthy(self.path, now=1899))
        self.assertFalse(healthy(self.path, now=1901))

    def test_stopped_and_future_heartbeats_are_unhealthy(self):
        self.heartbeat.mark("stopped")
        self.assertFalse(healthy(self.path, now=1000))
        self.heartbeat.mark("idle")
        self.assertFalse(healthy(self.path, now=999))

    def test_dead_process_is_unhealthy(self):
        self.heartbeat.mark("idle")
        from unittest.mock import patch
        with patch("alfred.health.os.kill", side_effect=ProcessLookupError):
            self.assertFalse(healthy(self.path, now=1000))

    def test_atomic_private_heartbeat_contains_no_cycle_data(self):
        self.heartbeat.mark("busy")
        self.assertEqual(json.loads(self.path.read_text()),
                         {"phase": "busy", "at": 1000.0, "pid": os.getpid()})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.heartbeat.mark("idle")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_long_idle_wait_refreshes_without_starting_new_cycle(self):
        stop = Mock()
        wall = [100.0]
        delays = []
        def wait(seconds):
            delays.append(seconds)
            wall[0] += seconds
            self.clock.return_value += seconds
            self.assertTrue(healthy(self.path, now=self.clock.return_value))
            return False
        stop.wait.side_effect = wait
        stop.is_set.return_value = False
        wait_until(stop, 175, self.heartbeat, wall_clock=lambda: wall[0])
        self.assertEqual(delays, [30, 30, 15])
        self.assertTrue(healthy(self.path, now=self.clock.return_value))

    def test_idle_wait_stops_promptly_on_shutdown(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        wait_until(stop, 1000, self.heartbeat, wall_clock=lambda: 0)
        stop.wait.assert_called_once_with(30)

    def test_no_path_disables_local_heartbeat(self):
        Heartbeat(None).mark("idle")
        self.assertFalse(self.path.exists())
