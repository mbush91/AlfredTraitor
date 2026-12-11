from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
import os
import re
from alfred.risk import RiskSettings
from alfred.agent_runtime import AgentLimits
from alfred.adaptive_schedule import AdaptiveCadence

@dataclass(frozen=True)
class Settings:
    mode: str
    interval_seconds: int
    model: str
    database_path: Path
    monitor_enabled: bool = False
    agent_enabled: bool = False
    risk_settings: RiskSettings = RiskSettings()
    agent_limits: AgentLimits = AgentLimits()
    adaptive_cadence: AdaptiveCadence = AdaptiveCadence()
    monitor_interval_seconds: int | None = None
    market_session_cadence_enabled: bool = False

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
        def bounded_integer(key, default, maximum):
            raw = env.get(key, str(default))
            if (not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,6}", raw)
                    or not 1 <= int(raw) <= maximum):
                raise ValueError(f"{key} must be an integer between 1 and {maximum}")
            return int(raw)

        defaults = AgentLimits()
        limits = AgentLimits(
            max_turns=bounded_integer("AI_MAX_TURNS", defaults.max_turns, 64),
            max_calls=bounded_integer("AI_MAX_TOOL_CALLS", defaults.max_calls, 64),
            max_result_bytes=bounded_integer("AI_MAX_RESULT_BYTES", defaults.max_result_bytes, 65536),
            max_context_bytes=bounded_integer("AI_MAX_CONTEXT_BYTES", defaults.max_context_bytes, 262144),
        )
        adaptive = env.get("ADAPTIVE_CADENCE_ENABLED", "false")
        if adaptive not in ("true", "false"):
            raise ValueError("ADAPTIVE_CADENCE_ENABLED must be true or false")
        cadence = AdaptiveCadence(
            enabled=adaptive == "true",
            min_interval_seconds=bounded_integer("ADAPTIVE_MIN_INTERVAL_SECONDS", 60, 86400),
            max_interval_seconds=bounded_integer("ADAPTIVE_MAX_INTERVAL_SECONDS", 86400, 86400),
        )
        if cadence.enabled and not cadence.min_interval_seconds <= interval <= cadence.max_interval_seconds:
            raise ValueError("Adaptive bounds must contain CYCLE_INTERVAL_SECONDS")
        monitor_interval = None
        if env.get("MONITOR_INTERVAL_SECONDS", "") != "":
            if monitor != "true":
                raise ValueError("MONITOR_INTERVAL_SECONDS requires ALPACA_MONITOR_ENABLED=true")
            monitor_interval = bounded_integer("MONITOR_INTERVAL_SECONDS", 60, 86400)
        session = env.get("MARKET_SESSION_CADENCE_ENABLED", "false")
        if session not in ("true", "false"):
            raise ValueError("MARKET_SESSION_CADENCE_ENABLED must be true or false")
        if session == "true":
            if not cadence.enabled or agent != "true":
                raise ValueError("Market session cadence requires adaptive AI scheduling")
            if monitor == "true" and monitor_interval is None:
                raise ValueError("Market session cadence requires independent enabled monitoring")
        return cls(mode, interval, model, Path(path), monitor == "true", agent == "true",
                   risk, limits, cadence, monitor_interval, session == "true")
