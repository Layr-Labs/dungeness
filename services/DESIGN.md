# Gateway design

The gateway mediates model access and candidate evaluation for one run: it
applies the trusted access-route registry, authenticates upstream requests,
enforces request and usage policy, serves assigned problem resources, proxies
stateless scoring, and appends canonical usage events. It is a runtime
component, not a credential store, login service, or harness framework;
Dungeness does not refresh accounts or retry inference on the harness's behalf.

For system topology, container isolation, and the request lifecycle, see
[runtime architecture](../docs/architecture.md),
[network isolation](../docs/network-isolation.md),
[model access and authentication](../docs/model-access.md), and
[gateway request policy](../docs/gateway-request-policy.md). Harness authors
should start with
[required request-error handling](../docs/command-harness.md#required-request-error-handling).

## Ownership

| Component | Responsibility |
| --- | --- |
| Trusted caller | Select the problem, harness, models, access routes, prices, credentials, and limits. |
| Compiler | Validate inputs and render the task, service topology, mounts, and model allowlist. |
| Credential resolver | Stage selected secrets privately; retain them until the containers stop. |
| Execution adapter | Start the run, handle interruption, finalize records, and clean up. |
| Gateway | Authenticate and validate model requests, meter usage, serve assigned resources, mediate stateless evaluation, and record events. |
| Harness | Implement the research loop, model client, tools, request recovery, and candidate selection. |
| Problem/evaluator | Define the task, candidate format, validity, and scoring. |

Dungeness records execution evidence (`usage/events.jsonl` and derived
`usage/summary.json`). Acceptance, attestation, result sealing, publication, and
leaderboard policy belong to the enclosing platform. Response and trace
filtering redacts known literal credential values, not transformed secrets; run
traces can contain prompts, source, tool output, and responses and should be
stored accordingly.

See [model-access terminology](../docs/model-access.md) and
[integrating model access](../docs/integrating-model-access.md).

## Access registry boundary

- [`gateway/model-access.json`](gateway/model-access.json) is the single
  registry of fixed upstream URLs, supported operations, authentication recipes,
  usage interpretation, and `error_contract` settings, loaded by
  `gateway/model_access.py` and shared by the compiler, credential resolver, and
  HTTP handler. Optional legacy `gateway/providers.json` files are translated
  into the same registry with conflicts rejected.
- The public configuration field remains `provider` for compatibility (for
  example, `openai` for API-key access vs. `openai-chatgpt` for ChatGPT Codex
  account access); neither selects a harness.
- `dungeness.credential_access.prepare_credentials` stages only selected values
  and recipe-required JSON fields and returns private paths, not secret values.
- Upstream destinations cannot be overridden by run environment variables
  (`*_UPSTREAM_BASE_URL` must agree with the registry; there is no production
  switch for arbitrary upstream URLs). Tests substitute synthetic destinations
  in trusted fixture code before starting the gateway.

## Implementation map

| Module | Responsibility |
| --- | --- |
| `gateway.py` | Stable HTTP entrypoint, middleware, routes, and lifecycle. |
| `model-access.json` | Maintained endpoints, operations, authentication recipes, and error contracts. |
| `access_config.py`, `model_access.py`, `provider_profiles.py` | Configuration validation, shared registry interface, and legacy profile loading. |
| `access_selection.py` | Resolve endpoint/auth selections to trusted routes without transplanting config. |
| `gateway_auth.py` | Private credential reads and authentication recipes. |
| `gateway_models.py` | Protocol/model mapping, response interpretation, cache TTL resolution, and usage extraction. |
| `gateway_evaluator.py` | Gateway-mediated `/evaluator/status` and `/evaluator/score` proxy, slot queue, and passing-candidate retention. |
| `gateway_google.py` | Native Gemini/Vertex request policy and usage receipts. |
| `gateway_typesafe.py` | TypeSafe System One request validation and pre-generation rejection contract. |
| `gateway_request_policy.py`, `gateway_reservations.py` | Request validation, opt-in generation limits, and legacy offline estimates. |
| `gateway_runtime.py` | Per-run request orchestration, admission queueing, deadlines, and response draining. |
| `gateway_stream.py` | Protocol completion barriers behind accounting without buffering ordinary output. |
| `gateway_usage.py`, `gateway_pricing.py` | Actual-spend ledger, canonical events, limits, and reference pricing. |
| `gateway_provider_cost.py` | Provider-reported charge extraction and bounded OpenRouter generation lookups. |
| `gateway_errors.py`, `gateway_history_diagnostics.py` | Recovery decisions (`STOP_CODES`) and safe structural diagnostics. |
| `gateway_security.py` | Bounded I/O (`MAX_ACTIVE_REQUESTS`), literal credential redaction, and safe provider errors. |
| `gateway_web.py` | Compatibility helpers for historical web records; no outbound web implementation. |

Implementation modules do not import `gateway.py`. Historical exports remain
available there for callers, but new integrations should use the documented
file/CLI contract or `dungeness.credential_access`.

## Validation

- `make check`: offline behavior and the separate pinned Harbor SDK contract.
- `python3 script/check-gateway-isolation.py`: synthetic inference,
  authentication, accounting, credential redaction, private mounts, and
  container hardening.
- `make check-run-isolation`: two simultaneous run topologies, own-run
  operation, host/other-run denial, and IPv4/IPv6 isolation.

Docker tests require a compatible local engine and use no real model account.
See [development](../docs/development.md) and
[runtime upgrades](../docs/migration.md) for consumer validation and the limits
of a local smoke test.
