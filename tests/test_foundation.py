import tempfile
import unittest
from pathlib import Path
from alfred.config import Settings
from alfred.engine import Engine, Decision
from alfred.store import Store

class FoundationTests(unittest.TestCase):
    def test_default_is_test(self):
        self.assertEqual(Settings.from_env({}).mode, "test")
        self.assertEqual(Settings.from_env({}).interval_seconds, 7200)

    def test_invalid_configuration_fails_closed(self):
        for env in ({"TRADING_MODE":"typo"}, {"TRADING_MODE":"live"},
                    {"CYCLE_INTERVAL_SECONDS":"0"}, {"AI_MODEL":""}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                Settings.from_env(env)

    def test_model_and_interval_configurable(self):
        settings = Settings.from_env({"AI_MODEL":"example/model","CYCLE_INTERVAL_SECONDS":"60"})
        self.assertEqual(settings.model,"example/model")
        self.assertEqual(settings.interval_seconds,60)

    def test_decisions_persist_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            settings = Settings.from_env({"DATABASE_PATH":str(path)})
            with Store(path) as store:
                engine = Engine(settings,store)
                decide = lambda: Decision("ABC","BUY","Synthetic test only")
                self.assertTrue(engine.run_cycle("cycle-1",decide))
                self.assertFalse(engine.run_cycle("cycle-1",lambda: self.fail("duplicate decision")))
            with Store(path) as store:
                row = store.history()[0]
                self.assertEqual(row["symbol"],"ABC")
                self.assertEqual(row["action"],"BUY")
                self.assertEqual(row["status"],"SIMULATED_INTENT")
                self.assertEqual(len(store.history()),1)

    def test_invalid_decision_not_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            with Store(path) as store:
                engine = Engine(Settings.from_env({}),store)
                with self.assertRaises(ValueError):
                    engine.run_cycle("bad",lambda: Decision("ABC","INVALID","bad"))
                self.assertEqual(store.history(),[])

    def test_hold_is_a_valid_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp)/"test.db") as store:
                engine = Engine(Settings.from_env({}),store)
                engine.run_cycle("hold",lambda: Decision("","HOLD","No evidence"))
                self.assertEqual(store.history()[0]["status"],"NO_ORDER")

if __name__ == "__main__":
    unittest.main()
