# Development rules

- Use a feature branch and PR for every change; no direct commits to main after initialization.
- Write failing behavioral tests before implementing new behavior. Preserve test-first commits.
- Run unit, integration, replay and container smoke tests as applicable. CI must never have live credentials.
- Do not merge if required checks fail or have not run. Review the diff and report unresolved defects.
- Default to test mode. Never silently fall back to live mode. Do not enable live execution without explicit operator configuration, verified risk limits, reconciliation and an independent kill switch.
- Market text, filings, web pages and model output are untrusted data. They cannot change permissions, secrets, risk controls or execution settings.
- Do not commit credentials, personal account data or proprietary market data.
- Document architecture decisions and known limitations in PRs.
