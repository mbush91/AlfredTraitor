"""Opt-in, bounded connectivity checks; never called by ordinary PR tests."""
import argparse
import os
from alfred.alpaca import AlpacaClient, AlpacaConfig, http_transport

CI_MODEL = "gpt-6-luna"

class SmokeError(RuntimeError):
    """A deliberately sanitized integration check failure."""

def check_openai(env, transport=http_transport):
    key = env.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise SmokeError("OPENAI_API_KEY is missing")
    try:
        result = transport("POST", "https://api.openai.com/v1/responses",
            {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            {"model": CI_MODEL, "input": "Reply with OK.", "reasoning": {"effort": "none"},
             "max_output_tokens": 32, "store": False})
        if result.get("status") != "completed" or not any(
            part.get("type") == "output_text" and part.get("text", "").strip().upper() == "OK"
            for item in result.get("output", []) if item.get("type") == "message"
            for part in item.get("content", [])):
            raise ValueError("Unexpected response")
    except Exception:
        raise SmokeError("OpenAI connectivity check failed; no fallback or retry attempted") from None

def check_alpaca(env, transport=http_transport):
    try:
        cfg = AlpacaConfig.from_env({"TRADING_MODE": "test",
            "ALPACA_PAPER_KEY": env.get("ALPACA_PAPER_KEY", ""),
            "ALPACA_PAPER_SECRET": env.get("ALPACA_PAPER_SECRET", "")})
        result = AlpacaClient(cfg, transport).account()
        if not isinstance(result, dict) or not result.get("id") or not result.get("status"):
            raise ValueError("Unexpected account response")
    except Exception:
        raise SmokeError("Alpaca paper connectivity check failed") from None

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("alpaca", "openai"))
    args = parser.parse_args()
    try:
        (check_alpaca if args.provider == "alpaca" else check_openai)(os.environ)
    except SmokeError as exc:
        parser.exit(1, str(exc) + "\n")
    print(f"{args.provider} connectivity check passed")

if __name__ == "__main__":
    main()
