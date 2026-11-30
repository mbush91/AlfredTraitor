# Credentialed integration tests

Ordinary CI runs mocked tests and Docker smoke checks without credentials or paid API calls. The separate **API integration smoke** workflow is manual-only and restricted to the main branch. It reads an Alpaca paper account once, then submits one minimal OpenAI Responses API request. No brokerage mutations are performed.

Repository Actions secrets: ALPACA_PAPER_KEY, ALPACA_PAPER_SECRET, OPENAI_API_KEY. Never add live credentials. Secret values are passed only to the corresponding workflow step. Use a dedicated low-limit OpenAI API key; no secret values are printed. Restrict repository write access and main merges because trusted workflow code can access repository secrets.

The OpenAI test uses gpt-6-luna, reasoning effort none, at most 32 output tokens, a fixed short prompt, no tools, store false, no retries or fallback. At published standard rates on 2026-11-30 ($0.10/M input and $0.50/M output), the raw token cost should be a small fraction of one cent per invocation. Actual billing and model access depend on the API account. This is not a project-wide hard spend cap. Review https://developers.openai.com/api/docs/models/gpt-6-luna before model changes.

Run via Actions > API integration smoke > Run workflow > main. Missing credentials, unexpected responses, unavailable models or exhausted quota fail the check. No automatic dispatch is configured. These smoke checks validate connectivity only, not production strategy or model quality.
