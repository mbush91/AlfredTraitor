"""Operator-only paper connectivity check; never submits, cancels or stores orders."""
import json
import os

from alfred.alpaca import AlpacaClient, AlpacaConfig, http_transport
from alfred.market_tools import _time
from alfred.portfolio import _object, read_portfolio_snapshot


class PaperProbeError(RuntimeError):
    pass


def probe_paper(env, transport=http_transport):
    if (env.get("TRADING_MODE", "test") != "test"
            or env.get("ALPACA_LIVE_WRITES_ENABLED", "false") != "false"
            or env.get("PAPER_EXECUTION_ENABLED", "false") != "false"):
        raise PaperProbeError("Paper probe requires test mode and disabled execution")
    try:
        config = AlpacaConfig.from_env(env)
        broker = AlpacaClient(config, transport)
        _, account, _, _ = read_portfolio_snapshot(broker)
        clock = _object(broker.clock())
        _time(clock.get("timestamp"))
        if type(clock.get("is_open")) is not bool:
            raise ValueError("Invalid market clock")
        return {
            "paper_reads_verified": True,
            "account_active_unblocked": account["status"] == "ACTIVE" and not account["trading_blocked"],
            "market_open_reported": clock["is_open"],
            "execution_readiness_verified": False,
        }
    except Exception:
        raise PaperProbeError("Paper portfolio or clock probe failed") from None


def main():
    try:
        report = probe_paper(os.environ)
    except PaperProbeError:
        print(json.dumps({"paper_reads_verified": False,
                          "error": "paper_probe_failed",
                          "execution_readiness_verified": False}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
