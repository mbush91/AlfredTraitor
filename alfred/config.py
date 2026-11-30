from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
import os

@dataclass(frozen=True)
class Settings:
    mode: str
    interval_seconds: int
    model: str
    database_path: Path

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
        return cls(mode, interval, model, Path(path))
