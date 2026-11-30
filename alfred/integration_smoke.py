"""Opt-in, bounded connectivity checks; never called by ordinary PR tests."""
import argparse
import os
from alfred.alpaca import AlpacaClient, AlpacaConfig, BrokerHTTPError, http_transport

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
    except BrokerHTTPError as exc:
        # Only print the numeric HTTP status and statically allowlisted code.
        detail = f"HTTP {exc.status}"
        if exc.provider_code:
            detail += f" ({exc.provider_code})"
        raise SmokeError(f"OpenAI connectivity check failed: {detail}; no fallback or retry attempted") from None
    except Exception:
        raise SmokeError("OpenAI connectivity check failed: transport or JSON error; no fallback or retry attempted") from None
    try:
        if result.get("status") != "completed":
            raise SmokeError("OpenAI response did not complete; no fallback or retry attempted")
        if not any(
            part.get("type") == "output_text" and isinstance(part.get("text"), str)
            and part["text"].strip()
            for item in result.get("output", []) if item.get("type") == "message"
            for part in item.get("content", [])):
            raise SmokeError("OpenAI response contained no usable text; no fallback or retry attempted")
    except SmokeError:
        raise
    except (AttributeError, TypeError, KeyError):
        raise SmokeError("OpenAI response format invalid; no fallback or retry attempted") from None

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
