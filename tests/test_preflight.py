import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from alfred.preflight import DeploymentConfig, configuration_report


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "missing" / "journal.db"
        self.env = {"DATABASE_PATH": str(self.path)}

    def research_env(self):
        return dict(self.env, AI_AGENT_ENABLED="true", AI_MODEL="example",
                    ALPACA_PAPER_KEY="private-paper-key",
                    ALPACA_PAPER_SECRET="private-paper-secret",
                    OPENAI_API_KEY="private-model-key",
                    AI_MAX_INPUT_TOKENS="10000", AI_MAX_OUTPUT_TOKENS="128",
                    AI_CYCLE_BUDGET_USD="1", AI_INPUT_USD_PER_MTOK="1",
                    AI_OUTPUT_USD_PER_MTOK="1", AI_REASONING_EFFORT="none")

    def test_offline_defaults_no_storage_or_network_required(self):
        config = DeploymentConfig.from_env(self.env)
        report = configuration_report(config)
        self.assertTrue(report["configuration_valid"])
        self.assertFalse(report["provider_connectivity_verified"])
        self.assertFalse(report["execution_readiness_verified"])
        self.assertFalse(report["agent_enabled"])
        self.assertFalse(self.path.parent.exists())

    def test_research_configuration_validated_and_redacted(self):
        config = DeploymentConfig.from_env(self.research_env())
        report = configuration_report(config)
        self.assertTrue(report["agent_enabled"])
        self.assertFalse(report["paper_execution_enabled"])
        self.assertNotIn("private-", repr(config))
        self.assertNotIn("private-", json.dumps(report))
        self.assertNotIn(str(self.path), json.dumps(report))

    def test_enabled_provider_requires_credentials_and_valid_settings(self):
        for env in (dict(self.env, ALPACA_MONITOR_ENABLED="true"),
                    dict(self.research_env(), OPENAI_API_KEY=""),
                    dict(self.research_env(), AI_CYCLE_BUDGET_USD="NaN"),
                    dict(self.research_env(), SEC_USER_AGENT="invalid"),
                    dict(self.env, TRADING_MODE="live"),
                    dict(self.env, ALPACA_LIVE_WRITES_ENABLED="true")):
            with self.subTest(keys=sorted(env)), self.assertRaises(ValueError):
                DeploymentConfig.from_env(env)
        self.assertFalse(self.path.parent.exists())

    def test_disabled_features_do_not_require_credentials(self):
        config = DeploymentConfig.from_env(dict(self.env, OPENAI_API_KEY="",
            ALPACA_PAPER_KEY="", SEC_USER_AGENT="invalid"))
        self.assertIsNone(config.broker)
        self.assertIsNone(config.model)
        self.assertIsNone(config.sec)

    def cli(self, module, extra, *args):
        env = dict(os.environ, TRADING_MODE="test", ALPACA_MONITOR_ENABLED="false",
                   AI_AGENT_ENABLED="false", PAPER_EXECUTION_ENABLED="false",
                   ALPACA_LIVE_WRITES_ENABLED="false", AI_MODEL="disabled",
                   DATABASE_PATH=str(self.path), CYCLE_INTERVAL_SECONDS="7200",
                   ALFRED_HEALTH_PATH=str(self.path.parent / "heartbeat.json"))
        env.update(extra)
        return subprocess.run([sys.executable, "-m", module, *args],
                              env=env, capture_output=True, text=True, timeout=15)

    def test_cli_preflight_does_not_create_storage(self):
        result = self.cli("alfred.preflight", {})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["configuration_valid"])
        self.assertFalse(self.path.parent.exists())

    def test_invalid_startup_and_preflight_fail_before_storage(self):
        for module, args in (("alfred.preflight", ()), ("alfred", ("--once",))):
            result = self.cli(module, {"AI_AGENT_ENABLED": "true", "AI_MODEL": "example",
                                      "ALPACA_PAPER_KEY": "private-key",
                                      "ALPACA_PAPER_SECRET": ""}, *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("private-key", result.stdout + result.stderr)
            self.assertFalse(self.path.parent.exists())
