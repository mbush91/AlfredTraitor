"""Validate operator configuration without starting providers or touching storage."""
from dataclasses import asdict, dataclass, field
import json
import os

from alfred.alpaca import AlpacaConfig
from alfred.config import Settings
from alfred.openai_agent import OpenAISettings
from alfred.sec_research import SecResearch


@dataclass(frozen=True)
class DeploymentConfig:
    settings: Settings = field(repr=False)
    broker: AlpacaConfig | None = field(default=None, repr=False)
    model: OpenAISettings | None = field(default=None, repr=False)
    sec: SecResearch | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        settings = Settings.from_env(env)
        if env.get("ALPACA_LIVE_WRITES_ENABLED", "false") != "false":
            raise ValueError("ALPACA_LIVE_WRITES_ENABLED must be false")
        broker = (AlpacaConfig.from_env(env)
                  if settings.monitor_enabled or settings.agent_enabled else None)
        model = OpenAISettings.from_env(env) if settings.agent_enabled else None
        user_agent = env.get("SEC_USER_AGENT", "") if settings.agent_enabled else ""
        sec = SecResearch(user_agent) if user_agent else None
        return cls(settings, broker, model, sec)


def configuration_report(config):
    settings = config.settings
    return {
        "configuration_valid": True,
        "mode": "test",
        "monitor_enabled": settings.monitor_enabled,
        "monitor_interval_seconds": settings.monitor_interval_seconds,
        "agent_enabled": settings.agent_enabled,
        "agent_limits": asdict(settings.agent_limits),
        "adaptive_cadence": asdict(settings.adaptive_cadence),
        "market_session_cadence_enabled": settings.market_session_cadence_enabled,
        "paper_execution_enabled": settings.paper_execution_enabled,
        "sec_enabled": config.sec is not None,
        "provider_connectivity_verified": False,
        "storage_verified": False,
        "execution_readiness_verified": False,
    }


def main():
    try:
        config = DeploymentConfig.from_env()
    except (ValueError, TypeError, OverflowError):
        print(json.dumps({"configuration_valid": False,
                          "error": "invalid_configuration",
                          "provider_connectivity_verified": False,
                          "storage_verified": False,
                          "execution_readiness_verified": False}))
        return 1
    print(json.dumps(configuration_report(config), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
