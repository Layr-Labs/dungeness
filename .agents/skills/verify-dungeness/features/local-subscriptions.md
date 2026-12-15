# Local subscriptions and access routes

Dungeness exposes account/subscription routes (`openai-chatgpt` and `claude-subscription`) alongside API-key routes through a single validated registry (`model-access.json`), staging only recipe-selected credential fields privately for the gateway with explicit expiry checks and no silent fallback.

## Sub-features

- `routes-discovery` lists all eleven registered access routes and the public access-policy SHA-256 via `dungeness providers --details` without reading secrets.
- `subscription-chatgpt` stages `tokens.access_token` and `tokens.account_id` from a `0600` `DUNGENESS_CODEX_AUTH_FILE` snapshot for `openai-chatgpt` (`/model/chatgpt/v1/responses`), omitting refresh tokens and unrelated login metadata.
- `subscription-claude` stages `TESTBED_CLAUDE_ACCESS_TOKEN` and `TESTBED_CLAUDE_ACCESS_TOKEN_EXPIRES_AT` for `claude-subscription` (`/model/claude-subscription/v1/messages`) and rejects expired tokens before admission.
- `subscription-no-fallback` fails closed on missing, malformed, world-readable, or expired credential files without falling back to API keys or refreshing tokens.
- `subscription-redaction` strips literal access tokens, ID tokens, and account IDs from responses, logs, and usage artifacts.

## How to get to it (user POV)

- Inspect registered routes, fixed upstream URLs, required credential inputs, and policy digest with `python dungeness providers --details`.
- Select `provider: openai-chatgpt` (with `DUNGENESS_CODEX_AUTH_FILE`) or `provider: claude-subscription` (with `TESTBED_CLAUDE_ACCESS_TOKEN` and `TESTBED_CLAUDE_ACCESS_TOKEN_EXPIRES_AT`) in a run spec or package spec.

## Driving it with verify-runtime and gateway-isolation

Preconditions:

- Python 3.12 `uv` environment is available.
- Local Docker engine is available for synthetic multi-route container verification.

- **Route registry and policy digest check.** Run `uv run --isolated --locked --python 3.12 python dungeness providers --details`. Stdout emits JSON containing all eleven routes (including `openai-chatgpt` and `claude-subscription`) and `access_policy.sha256` matching `EXPECTED_POLICY_SHA256` in `script/verify-runtime.py`.
- **Offline credential staging, expiry, and no-fallback unit suites.** Run `PYTHONPATH=src:services/gateway uv run --locked --group gateway python -m unittest discover -s tests -p 'test_credential_*.py'` and `PYTHONPATH=src:services/gateway uv run --locked --group gateway python -m unittest discover -s services/gateway/tests -p 'test_claude_subscription.py'` (plus `test_private_auth_files.py` and `test_credential_boundary.py` under `services/gateway/tests`; all included in `make check`). All suites exit `0`.
- **Synthetic Docker route and redaction check.** Run `python3 script/check-gateway-isolation.py` (or `python3 script/verify-runtime.py --leg gateway-isolation` offline). Proves `/model/chatgpt/v1/responses` (3 redacted values: access token, ID token, account ID) and `/model/claude-subscription/v1/messages` (1 redacted access token) succeed against the synthetic mock, settle usage, and leak zero credentials into Docker env, container logs, or `usage/`.
- **Registry fault proofs.** Run `python3 script/verify-runtime.py --fault missing-route` and `python3 script/verify-runtime.py --fault wrong-policy-digest`. Both fail at their expected `VERIFY:` assertions in `.verify/<fault>/evidence.json`.

## Gotchas

- Synthetic tests prove wire compatibility, staging permissions (`0600`), expiry enforcement, redaction, and no-fallback behavior; they do not prove live account entitlement, provider billing, or upstream quota.
- Both file-based credential inputs require a regular `0600` file with one hard link (no symlinks) and size at most 128 KiB; loose permissions fail closed.
- After an intentional change to `services/gateway/model-access.json`, update `ROUTES` and `EXPECTED_POLICY_SHA256` in `script/verify-runtime.py` from `dungeness providers --details`.
