from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
import os
from alfred.risk import RiskSettings

@dataclass(frozen=True)
class Settings:
    mode: str
    interval_seconds: int
    model: str
    database_path: Path
    monitor_enabled: bool = False
    agent_enabled: bool = False
    risk_settings: RiskSettings = RiskSettings()

    @property
    def paper_execution_enabled(self):
        return self.risk_settings.enabled

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        mode = env.get("TRADING_MODE", "test")
        if mode != "test":
            raise ValueError("Only test mode is supported; live execution is not implemented")
        try:
            interval = int(env.get("CYCLE_INTERVAL_SECONDS", "7200"))
        except ValueError as exc:
            raise ValueError("CYCLE_INTERVAL_SECONDS must be a positive integer") from exc
        if interval <= 0:
            raise ValueError("CYCLE_INTERVAL_SECONDS must be positive")
        model = env.get("AI_MODEL", "disabled").strip()
        if not model:
            raise ValueError("AI_MODEL must not be empty")
        path = env.get("DATABASE_PATH", "data/alfred.db").strip()
        if not path:
            raise ValueError("DATABASE_PATH must not be empty")
        monitor = env.get("ALPACA_MONITOR_ENABLED", "false")
        if monitor not in ("true", "false"):
            raise ValueError("ALPACA_MONITOR_ENABLED must be true or false")
        agent = env.get("AI_AGENT_ENABLED", "false")
        if agent not in ("true", "false"):
            raise ValueError("AI_AGENT_ENABLED must be true or false")
        if agent == "true" and model == "disabled":
            raise ValueError("AI_AGENT_ENABLED requires an explicit AI_MODEL")
        risk = RiskSettings.from_env(env)
        if risk.enabled and agent != "true":
            raise ValueError("PAPER_EXECUTION_ENABLED requires AI_AGENT_ENABLED=true")
        return cls(mode, interval, model, Path(path), monitor == "true", agent == "true", risk)
