# Error handling and recovery

A rejected model request does not automatically end a research run. The gateway
uses an explicit `STOP_CODES` list in
[`gateway_errors.py`](../services/gateway/gateway_errors.py); all other errors
leave the run open. Read the structured recovery fields in `diagnostic`
(request and admission errors) or `error` (provider and transport-bound errors)
rather than inferring recovery from HTTP status or subprocess exit code alone.

## Recovery contract

| Case | `run_action` | `retryable` | Harness action |
| --- | --- | --- | --- |
| Invalid history, unsupported input/tool, unauthorized model, excessive output limit | `continue` | `false` | Correct the request or choose another supported approach; do not resend unchanged. |
| Wait timeout (`model_concurrency_limit`), queue full (`model_queue_full`), or HTTP capacity full (`gateway_capacity`) | `continue` | `true` | Honor `Retry-After`; retry with bounded backoff. Not sent upstream. |
| Connection/pool failure known to occur before dispatch | `continue` | `true` | Retry with bounded backoff. Failed attempt counts toward the request limit. |
| Provider rate limit or transient failure with settled accounting | `continue` | `true` | Honor `Retry-After`; retry with bounded backoff while time and budget permit. |
| Actual request, token, or spend limit exhausted | `stop` | `false` | Stop model calls; save and verify the best candidate. |
| Credentials unavailable, auth/access denied, or required operator config missing | `stop` | `false` | Preserve completed work and report the safe error and `request_id`. |
| Unknown charges after dispatch, incomplete accounting, or cancellation | `stop` | `false` | Preserve work; inspect accounting/status. Do not start a paid replacement automatically. |
| Interrupted response with complete accounting | `continue` | `false` | Inspect the partial response; do not replay incomplete history or assume completion. |

Every structured model error includes `error_schema_version: 1`, `category`
(`run_stopping`, `retryable`, or `correctable`), `run_action` (`stop` or
`continue`), `action`, and `request_id`. `x-should-retry: false` prevents
supported SDKs from blindly retrying permanent request errors; temporary
admission pressure sends `x-should-retry: true` and `Retry-After: 1`. Unknown
request errors are nonfatal but are not permission to resend an unchanged
request. Bound all retries by attempts and the run deadline; the gateway never
retries inference on the harness's behalf.

`upstream_request_sent: true` records dispatch (not proof of provider receipt);
`false` means a local rejection or a known pre-dispatch transport failure.

## Harness responsibilities

A gateway response cannot force an SDK or subprocess to resume. Harness wrappers
must catch API errors and implement this contract:

- Inspect the stable `code`, `action`, `run_action`, and `retryable` fields, and
  retain safe diagnostics and `request_id`. Do not treat every HTTP 400 as fatal
  or every HTTP 429/500 as retryable.
- If an SDK or CLI exits on an API error, the wrapper must handle that outcome;
  `run_action: continue` does not restart the process or deliver feedback to the
  model. Use the framework's supported recovery interface.
- Do not fabricate successful responses, alter retained evidence, or silently
  strip signed/encrypted reasoning history. If safe correction is impossible,
  report that limitation and preserve the best result.
- Image inputs (including rendered PDF pages) are rejected as ordinary
  correctable errors; run local image processing or OCR inside the sandbox and
  send extracted text instead.
- Require a protocol completion event before considering streamed history
  complete.
- Before selecting the final candidate, collect outstanding evaluation results
  within the remaining run time and choose the best verified candidate
  available. Do not overwrite a newer verified improvement with an older
  checkpoint merely because the model subprocess exited.

## Pre-generation zero-token rejections (`error_contract`)

Whether a provider HTTP 400/429/529 rejection settles at zero tokens/credits
depends on the route's validated `error_contract` in
[`model-access.json`](../services/gateway/model-access.json)
(`gateway_runtime.py:pre_generation_rejection`):

- **`legacy` (default — `openai`, `openai-chatgpt`, `openrouter`, `google`, `google-vertex`, `xai`):**
  Settles only complete JSON HTTP 400 `invalid_request_error` envelopes
  (`{"error": {"type": "invalid_request_error", ...}}`). **Never settles HTTP
  429 or 529 at zero cost** — those leave accounting incomplete unless usage is
  reported.
- **`anthropic` (`anthropic`, `claude-subscription`, `amazon-bedrock-claude`):**
  Settles complete JSON HTTP 400 `invalid_request_error` and HTTP 429
  `rate_limit_error`. An explicit
  `details: {"error_code": "enforced_spend_limit_reached"}` returns
  `provider_usage_limit_reached`, `retryable: false`, and
  `action: check_provider_limits`. See
  [Anthropic errors](https://platform.claude.com/docs/en/api/errors) and
  [rate limits](https://platform.claude.com/docs/en/api/rate-limits).
- **`openai` (`amazon-bedrock-runtime`):** Settles complete JSON HTTP 400
  `invalid_request_error` and HTTP 429 `rate_limit_error` / `tokens` /
  `requests` (`rate_limit_exceeded`), or `insufficient_quota`
  (`provider_usage_limit_reached`, `retryable: false`,
  `action: check_provider_limits`).
- **`typesafe` (`typesafe`):** Settles complete JSON HTTP 429
  (`provider_rate_limited`) and HTTP 529 (`provider_unavailable`) envelopes with
  a single `error`, `message`, or `detail` key. See
  [Jev recovery](integrating-model-access.md#jev-with-chatgpt-subscription-access).

HTTP status alone is never sufficient: unknown error bodies, interrupted
responses, and routes without a matching contract still require accounting
evidence. When a rejection is retryable, a valid numeric provider `Retry-After`
(up to 7 days / 604,800 seconds) is forwarded without shortening it; honor that
cooldown within the run deadline. Failed attempts still count toward the request
limit, and any already-reported usage is retained.

## Transport diagnostics and interrupted streams

When an upstream request or stream raises an exception, the gateway records safe
`failure_category` and `failure_stage` fields on the `model.accounting` event
and emits `gateway.model_recovery_required`:

- **`failure_category`:** `upstream_request_deadline_exceeded`,
  `upstream_connect_timeout`, `upstream_read_timeout`,
  `upstream_transport_timeout`, `upstream_response_too_large` (64 MiB limit),
  `upstream_protocol_error`, `upstream_connection_error`, `gateway_cancelled`,
  or `transport_failure_unknown`.
- **`failure_stage`:** `upstream_request` (setup/headers), `upstream_stream`
  (streaming), or `upstream_response_body` (non-streaming body read).

These classify the observed boundary only; they do not establish whether the
provider, network, or local infrastructure caused the failure. No exception
message, URL, or credential is exposed.

An HTTP 200 can precede a failed stream. `status: stream_interrupted` describes
that transport outcome; `accounting_method` independently records whether usage
was captured. A stream with trusted usage remains accounted even if transport
subsequently fails. Without usage, accounting remains `unavailable`, further
model admissions fail closed, and downstream verifiers must not treat the
placeholder zero normalized cost as measured zero usage.

The upstream reader continues draining after the harness disconnects (bounded by
the [request deadline](gateway-request-policy.md#request-lifetime)) so final
usage can still arrive on the same request. Separate later requests are not a
reconciliation mechanism for a missing receipt; consumers must retain the
incomplete state rather than estimate usage or mint receipts from it. Local
harness tests cannot rule out future upstream interruptions.

## Evaluator endpoint errors

Gateway-mediated evaluation endpoints (`/evaluator/status` and
`/evaluator/score`, [`gateway_evaluator.py`](../services/gateway/gateway_evaluator.py))
return plain `{"error": "..."}` JSON payloads (separate from the model recovery
schema):

- **`400`:** Invalid query parameters, unsupported `Content-Type` (must be
  `application/octet-stream` or `application/x-tar`), missing/oversized payload
  (`DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES`, default 16 MiB, ceiling 32 MiB; HTTP
  middleware caps request bodies at 32 MiB, or 1 KiB on `/evaluator/status`,
  returning `413`), or a sidecar `400` for an invalid candidate archive. A
  sidecar `400` refunds the admitted submission slot (`evaluation.refunded`).
- **`404`:** No evaluator sidecar is assigned to the run.
- **`429`:** Evaluation queue (`DUNGENESS_EVALUATOR_MAX_WAITERS`, default 16,
  ceiling 32) or active evaluator HTTP pool (`MAX_ACTIVE_EVALUATOR_REQUESTS = 48`)
  is full (retryable; sends `Retry-After: 5`), or `submission budget exhausted`
  (records `evaluation.completed` with `status: "budget_rejected"`; stop
  submitting evaluations).
- **`499`** means the evaluation was cancelled. Cancellation while waiting for
  a slot consumes no submission. When a package harness exits during scoring,
  Dungeness cancels the outstanding evaluation, counts the dispatched submission
  and records `status: "cancelled"`. Earlier scores remain available. Final
  verification runs separately.
- **`503`** means the gateway is stopping before dispatch.
- **`502` / `504`:** Sidecar failure, invalid/oversized (> 64 MiB) response, or
  passing (`ok`/`valid`) response missing a finite score or verified
  `retained_candidate` (`502`); or evaluation timeout (`504`,
  `DUNGENESS_EVALUATOR_TIMEOUT_SECONDS`). Both consume the submission and record
  an `evaluation.completed` event with `status: "error"` or `"timeout"`.

## Testing recovery

Test the actual harness adapter/wrapper offline with a rejected request followed
by a corrected successful request, bounded retries, a stop condition, and an
evaluation finishing after the model subprocess exits. A gateway-only mock does
not prove that an unmodified agent CLI or wrapper recovers.

Run the gateway's offline recovery and transport suites (all upstream calls are
mocked):

```sh
PYTHONPATH=services/gateway python -m unittest discover \
  -s services/gateway/tests -p 'test_error_recovery.py'
PYTHONPATH=services/gateway python -m unittest discover -s services/gateway/tests
```

- `test_error_recovery.py` covers failure → correction → continuation, retained
  accounting/work, budget pressure vs. exhaustion, provider errors, transport
  uncertainty, and capability controls.
- `test_command_gateway.py` checks interrupted streams with and without final
  usage, safe failure labels, and unchanged admission behavior; `test_gateway.py`
  covers usage capture after downstream disconnects, signed history round trips,
  and accounting during shutdown. Add each newly observed failure as an offline
  reproduction before running another research experiment.
