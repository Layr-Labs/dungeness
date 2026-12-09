# Gateway request policy

This document specifies the gateway's request validation, generation limits,
concurrency and spend admission, request deadlines, transport diagnostics, and
error-recovery contract. For system topology and the high-level request
lifecycle, see [runtime architecture](architecture.md).

Every inference route validates requests **before provider traffic or model
admission** — in compiled command runs and standalone gateways alike, with or
without a model allowlist — independently of harness settings. Each
`model_access.models` profile selects a registered route through `provider` and
a model; compilation derives its fixed endpoint and authentication method, and
the gateway validates the selection at startup. Existing endpoint-based profiles
resolve to the same registered routes for compatibility.
`DUNGENESS_ACCESS_SELECTION` carries validated choices to the gateway, never
secrets or a replacement registry.

TypeSafe `systemone` uses the native text/JSON
[Jev contract](integrating-model-access.md#jev-with-chatgpt-subscription-access).
It accepts structured questions rather than chat history, and shares the run's
simultaneous model request limit and actual-spend ledger. The generation
controls below apply to the corresponding chat/generation APIs.

## Offline checks and output limits

Output limits are opt-in via `model_access.bounded_requests: true` (gateway env
`DUNGENESS_BOUNDED_REQUESTS=1`):

- The default ceiling is **65,536 output tokens per generation request**
  (`DUNGENESS_MAX_OUTPUT_TOKENS`), separate from the run's spending limit.
- Omitted generation limits default to up to **16,384** tokens (`min(maximum, 16384)`).
- Explicit limits within the ceiling are preserved; oversized explicit limits
  are rejected before generation, not silently truncated.
- Claude Code harnesses should set `CLAUDE_CODE_MAX_OUTPUT_TOKENS=64000`.
- This is a gateway policy, not the provider model's maximum output capacity.

With `bounded_requests: false` (or absent), the gateway neither inserts a
default output limit nor imposes this ceiling; the provider's own limits apply.
Capability checks and actual-spend admission remain enforced in either mode.
Typed System One calls do not acquire unsupported output-token fields or
exclusive dollar holds.

Check request fields and output limits offline without making calls:

```sh
uv run --locked --group gateway python tools/validate-model-request.py \
  --provider claude-subscription --operation messages --request request.json
```

The JSON request must include the selected model. The tool defaults to the
bundled YAML pricing schedule; use `--pricing PATH` for the caller's exact JSON
or YAML schedule. It checks the registered route/operation, body fields, and
output limits. Legacy `reservation_tokens` and `reservation_usd` output fields
are estimates for compatibility, not live admission requirements. The tool does
not validate credentials, live balance, provider eligibility, transport headers,
or actual upstream behavior. A strict mock can import `validate_generation` from
`services/gateway/gateway_reservations.py`. Rejected live requests emit a safe
`gateway.model_request_rejected` event without prompt or credential contents.

## Supported model requests

`dungeness-command-v1` accepts arbitrary installed programs, SDK loops,
subprocesses, and multi-agent systems, provided model traffic routes through the
gateway using supported native protocols.

External web search and fetch are disabled: `web_search.mode: disabled`, omitted
settings, and legacy `web_search.mode: optional` all set gateway search and
fetch budgets to zero. Assigned resources remain available through the internal
problem service. Provider-hosted search and browsing are always rejected in
model requests; client flags such as Codex `web_search=disabled` are additional
defenses, not the enforcement boundary.

The authoritative schemas live in
[`gateway_request_policy.py`](../services/gateway/gateway_request_policy.py)
(and [`gateway_google.py`](../services/gateway/gateway_google.py) /
[`gateway_typesafe.py`](../services/gateway/gateway_typesafe.py)). They cover
Responses (including ChatGPT compaction), Chat Completions, Anthropic Messages
and token counting, OpenRouter text completions, OpenAI embeddings, Google
`generateContent` / `streamGenerateContent`, and TypeSafe `systemone`. Routes
retain their native formats; Google harnesses use the
[native Google protocol](integrating-model-access.md#native-google-protocol).

- **Strict envelopes:** Unknown top-level fields, tool-envelope fields, protocol
  beta headers, and query parameters are rejected with HTTP 400. Unused optional
  control fields should be omitted; there is no agent-controlled policy bypass.
- **Supported tools:** Function tools, custom tools, recursively checked
  namespaces, local shell and patch tools, and the listed Anthropic client tools
  are supported. OpenAI `shell` requires `environment: {type: local}`. Tool
  discovery requires `execution: client`; discovered definitions receive the
  same recursive checks. Tool names are unrestricted (e.g., a local function
  named `web_search` can search bundled documents). Prompt text, JSON schemas,
  and tool arguments are data and are not scanned for forbidden words.
- **Rejected features:** Provider web search/fetch, MCP, file search, hosted
  shell/code execution, browser/computer tools, and unreviewed tool types are
  rejected — as are `plugins`, model fallbacks/presets (`models`, `route`),
  `background` inference, non-`auto`/`default` `service_tier` overrides,
  `:online` model aliases, and remote media references.
- **Explicit history only:** Provider conversation IDs, previous-response
  references, and item references are rejected because their hidden state cannot
  be inspected. Local tool calls/results, reasoning, and compaction history
  remain supported.
- **Content subset:** Text and local-tool data only. **Image, audio, and
  document input blocks are unsupported**, including locally rendered PDF pages
  and inline images (extract text locally from assigned PDFs before calling the
  model). When a pricing entry declares `text_only: true`, non-text
  inputs/outputs are rejected and reference costs are never presented as actual
  billed dollars. Adding a provider feature or content type requires a trusted
  schema review.
- **Methods, query markers, and headers:** Inference uses POST (body limit
  **8 MiB**, JSON nesting limit **64 levels**). Accepted query markers are
  `beta=true` on Messages and token-counting routes, and `alt=sse` on native
  Google streaming. Model listings use GET without body or query, are served
  locally from the trusted pricing catalog, and are filtered by the run's model
  allowlist. Arbitrary request headers, OpenAI organization/project selection,
  and opaque Codex routing/turn-state override headers are not forwarded.
- **`messages/count_tokens`:** Rejected before admission with
  `model_operation_unsupported`, `run_action: continue`, and
  `upstream_request_sent: false`. Its token estimate is not a generation usage
  receipt; no zero-cost accounting is invented, and the probe consumes no
  model-request allowance and does not block subsequent calls.

## Thinking controls

The harness sets thinking on each request; the gateway preserves these reviewed
fields. The selected upstream model determines which levels it supports.

| API | Request option |
| --- | --- |
| OpenAI Responses, including ChatGPT | `reasoning: {"effort": "high"}` |
| Anthropic Messages, including Claude subscription | `thinking: {"type": "enabled", "budget_tokens": 1024}`, or model-supported adaptive thinking with `output_config.effort` |
| Chat Completions | `reasoning_effort: "high"` |
| Native Google | `generationConfig.thinkingConfig` with `thinkingLevel`, `thinkingBudget`, or `includeThoughts` |

Google's SDK may serialize native fields as snake_case; these aliases are also
accepted and forwarded unchanged. Use either a thinking level or a thinking
budget, not both. The gateway does not map OpenAI reasoning effort to Google
thinking settings. See [native Google setup](integrating-model-access.md#native-google-protocol).

## Conversation history compatibility

History is validated per provider and API operation, separately from model,
tool, routing, and spending controls:

- OpenRouter Responses reasoning items support `format` and `signature`; Chat
  Completions uses `reasoning_details`. When present, `format` is inert metadata
  and must be a nonempty string of at most 128 characters.
- Google clients replay native `contents` and `parts`, including
  `thoughtSignature` and function-call/result associations, preserved unchanged.
  Signed history uses conservative budget admission; signature length is not
  treated as an input-token count. Configured OpenAI-compatible services retain
  their validated history extensions; Google routes do not expose that
  interface.
- The gateway preserves accepted history — including signatures, encrypted
  content, item order, and tool associations — without stripping fields.

Unknown history structures fail explicitly with HTTP 400 and diagnostic code
`conversation_history_rejected`. Diagnostics version 1 adds a structural `path`
(e.g., `input[87].content[1].type`), a fixed `validation_rule` (such as
`unsupported_content_type` or `unknown_field`), the request ID, provider/API
route, schema version, known item/block types and positions, and whether the
request reached the provider. Unknown field names and type values are never
echoed (unknown fields carry only a sorted `field_index`), and no prompt,
reasoning, signature, credential, or raw rejected body is copied. These details
are retained in `gateway.model_request_rejected` and sanitized local/owner
diagnostics, not public result descriptions.

Keep the run records and report the request ID and structural diagnostic. Do not
strip reasoning or signatures to work around a rejection, or automatically
restart a paid run. Operators can group reports by route, schema version, rule,
and known item/block type before releasing compatibility fixes together.

Streaming preserves accepted protocol history with literal credential-echo
filtering and accounting completion barriers (some protocols request usage
metadata, so this is not a byte-for-byte transparent proxy). Clients must retain
complete items delivered by `response.output_item.done` even when the final
response has an empty `output`, and must not treat unfinished items from an
interrupted stream as complete. Normal output streams immediately; completion
events and trailing usage events wait until accounting settles and the
simultaneous request slot is released. A rejected continuation does not erase
earlier accounting or candidates and does not trigger an automatic retry or
restart.

## OpenRouter account defaults, usage, and cache accounting

### Account defaults

OpenRouter can enable plugins at the account level, and its **Prevent overrides**
setting can force a plugin even when a request disables it
([provider documentation](https://openrouter.ai/docs/guides/features/plugins)).
Before enabling OpenRouter, the operator must disable account-default server
tools/plugins (including enforced defaults), keep that configuration in place,
and set in the operator's environment file:

```dotenv
TESTBED_OPENROUTER_INFERENCE_ONLY=1
```

The compiler passes this assertion only to the trusted gateway as
`DUNGENESS_OPENROUTER_INFERENCE_ONLY`. Without it, OpenRouter inference is
rejected before any upstream request. Agents cannot set it in a request or run
spec. The gateway rejects harness-supplied `plugins` and server tools and sends
no `plugins` configuration upstream (OpenRouter rejects even disabled `plugins`
entries when workspace server-tool policy blocks them). This flag is an operator
assertion, not an automated audit of the remote account; use a direct provider
route or leave OpenRouter disabled if that configuration cannot be guaranteed.

### Usage and charges

OpenRouter calls record provider-reported `billed_usd`, `billing_source`, and
`upstream_request_id` alongside pinned-price `normalized_usd` (the same gateway
code runs locally and in hosted evaluations). Charges come from response
`usage.cost` or a bounded HTTPS lookup of that exact generation when needed
(lookup credentials stay inside the gateway; the generation endpoint is not
exposed to the harness; shared-key balance deltas are never used). Missing
charges remain unknown and block further admissions. Actual charges and the
normalized ceiling both constrain the run; in-flight requests can still exceed a
cap. Cost records are not proof that a solver-authored local trace is genuine.

### Claude cache accounting

OpenRouter Chat Completions reports aggregate `cache_write_tokens` without the
native Anthropic 5m/1h breakdown. For duration-priced Claude models, the gateway
resolves that aggregate from the request's `cache_control` TTL: OpenRouter's
documented default is `5m`, and uniform explicit `5m` or `1h` markers use that
duration, recorded with basis `provider_usage_request_cache_ttl`
(provider-reported dollar charges remain independent of normalized reference
credits).

Mixed TTL markers on Chat Completions are rejected before model admission with
`run_action: continue`; use one TTL or the OpenRouter Messages route for mixed
durations. The gateway does not inspect tool arguments or JSON schemas as cache
directives. Native Messages accounting still requires a valid provider-reported
duration breakdown; unknown usage is never converted into a free call.
Reference: [OpenRouter prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching).

## Request lifetime

Each admitted model request has one absolute, monotonic deadline, defaulting to
**3,600 seconds**. Operators can override it with
`TESTBED_MODEL_REQUEST_TIMEOUT_SECONDS` (compiled runs) or
`DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS` (standalone gateway); the value must
be finite and positive and is not a harness request option. Connection
establishment is limited to **30 seconds**. Response headers, body reads, and
streaming drains after a client disconnect or stall share the absolute deadline,
with no shorter read-inactivity cutoff that would interrupt quiet reasoning.

Cleanup allows up to **5 additional seconds** to close upstream and **20
seconds** to reconcile OpenRouter charges. Expiry records
`upstream_request_deadline_exceeded` in the safe failure category; if streaming
headers were already sent, consult retained accounting diagnostics. Complete
usage already received is preserved and settled once; missing usage or charges
remain unknown and block further admissions (a timeout is never assumed to mean
free inference). Stopping the local connection does not guarantee the provider
stops computation or billing immediately.

Harness SDKs and CLIs should disable automatic transport/stream retries and let
one recovery layer interpret `run_action` and `retryable`. Wait at least as long
as the configured request deadline plus cleanup, or let the run supervisor stop
the harness at its research deadline. A buffering adapter may withhold HTTP
headers until completion; configure first-byte and response timeouts
accordingly. A client timeout or disconnect is not a gateway receipt and does
not authorize a replacement generation — otherwise a client can time out and
start another generation while the original is still running and consuming
budget.

### Transport diagnostics and interrupted streams

When an upstream request or stream raises an exception, the gateway records safe
`failure_category` and `failure_stage` fields on the `model.accounting` event
(and emits `gateway.model_recovery_required`):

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
the request deadline) so final usage can still arrive on the same request.
Separate later requests are not a reconciliation mechanism for a missing
receipt; consumers must retain the incomplete state rather than estimate usage
or mint receipts from it. Local harness tests cannot rule out future upstream
interruptions.

## Shared model spending and simultaneous requests

Every agent and subagent in a run shares one spending ledger and one concurrency
envelope across all providers and models:

- **Simultaneous model requests:** Default **4**. Run specs set
  `model_access.max_parallel_requests` in `1..16` (compiled to
  `DUNGENESS_MAX_PARALLEL_REQUESTS`; standalone gateways accept `1..64`). This
  limits upstream calls, not agents or local computations.
- **Wait queue:** When slots are busy, up to **16** requests wait in FIFO order
  for at most **30 seconds**. The gateway rechecks spending before dispatch.
  Queue overflow (`model_queue_full`) or wait timeout (`model_concurrency_limit`)
  returns HTTP 429 with `Retry-After: 1`, `x-should-retry: true`,
  `retryable: true`, `run_action: continue`, and `action: retry_with_backoff`.
  Cancelled or disconnected waiters are removed. Waiting/rejected requests incur
  no provider charge and do not consume the model-request count.
- **HTTP active-request cap:** The gateway middleware caps concurrent non-health
  HTTP requests at **24** (`MAX_ACTIVE_REQUESTS`), returning `gateway_capacity`
  (HTTP 429, `retryable: true`) when full.

Admission uses actual accounted spending, not estimated input bytes, cache
prices, or maximum completion cost. When spending reaches the run budget, no new
model calls start; already-running calls finish and their complete usage is
recorded. **The budget is an admission cutoff, not a guaranteed maximum provider
bill:** multiple in-flight calls can produce an overrun, and consumers must
account for recorded overrun rather than assuming a strict cash cap (a strict
provider bill limit requires a separate provider-enforced control).

With `bounded_requests: true` and an explicit token cap, conservative token
admission (including in-flight token holds) remains active without dollar
reservations: temporary token pressure queues, while a request larger than the
remaining token allowance is correctable. Without a token cap, there are no
token holds. Missing or unresolved accounting blocks new calls. The ledger
persists spending and pending request IDs across restarts; restarting cannot
reset a budget or erase an unknown charge.

Older specs may retain `bounded_requests` and `request_reservation_usd`; these
remain parseable, but neither selects cost reservations in this runtime
(`bounded_requests` still controls the opt-in generation limits above). Update
the execution runtime to get this behavior; a documentation or client-only
update does not change an older deployed gateway. The gateway never replays paid
requests automatically.

## Recovering from a rejected request

A rejected request does **not** automatically end the research run. The gateway
uses an explicit `STOP_CODES` list in
[`gateway_errors.py`](../services/gateway/gateway_errors.py); all other errors
leave the run open. Read the recovery fields in `diagnostic` (request/admission
errors) or `error` (provider/transport-bound errors) rather than inferring
recovery from HTTP status alone.

| Case | `run_action` | `retryable` | Harness action |
| --- | --- | --- | --- |
| Invalid history, unsupported input/tool, unauthorized model, excessive output limit | `continue` | `false` | Correct the request, then continue the same run. |
| Wait timeout (`model_concurrency_limit`), queue full (`model_queue_full`), or HTTP capacity full (`gateway_capacity`) | `continue` | `true` | Honor `Retry-After`; retry with bounded backoff. Not sent upstream. |
| Connection/pool failure known to occur before dispatch | `continue` | `true` | Retry with bounded backoff. Failed attempt counts toward request limit. |
| Provider rate limit or transient failure with settled accounting | `continue` | `true` | Retry with bounded backoff. |
| Actual request/token/spend limit exhausted | `stop` | `false` | Stop inference; save and verify the best candidate. |
| Credentials unavailable, auth/access denied, or required operator config missing | `stop` | `false` | Preserve work and report the safe error/request ID. |
| Unknown charges after dispatch, incomplete accounting, or cancellation | `stop` | `false` | Preserve work; inspect accounting/status. Do not start a paid replacement automatically. |
| Interrupted response with complete accounting | `continue` | `false` | Inspect the partial response; do not replay incomplete history or assume completion. |

Every structured error includes `error_schema_version: 1`, `category`
(`run_stopping`, `retryable`, or `correctable`), `run_action` (`stop` or
`continue`), `action`, and `request_id`. `x-should-retry: false` prevents
supported SDKs from blindly retrying permanent request errors; temporary
admission pressure sends `x-should-retry: true` and `Retry-After: 1`. Unknown
request errors are nonfatal but **not** permission to resend an unchanged
request. Bound all retries by attempts and the run deadline; the gateway never
retries inference on the harness's behalf.

### Pre-generation zero-token rejections (`error_contract`)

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
  `rate_limit_error`. An explicit `details: {"error_code": "enforced_spend_limit_reached"}`
  returns `provider_usage_limit_reached`, `retryable: false`, and
  `action: check_provider_limits`. See
  [Anthropic errors](https://platform.claude.com/docs/en/api/errors) and
  [rate limits](https://platform.claude.com/docs/en/api/rate-limits).
- **`openai` (`amazon-bedrock-runtime`):** Settles complete JSON HTTP 400
  `invalid_request_error` and HTTP 429 `rate_limit_error` / `tokens` / `requests`
  (`rate_limit_exceeded`), or `insufficient_quota`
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

### Client responsibilities

A gateway response cannot force an SDK or subprocess to resume; harness wrappers
must catch request failures and follow this contract (see
[required request-error handling](command-harness.md#required-request-error-handling)).
Do not treat every HTTP 400 as fatal or every HTTP 429 as retryable. Clients
must require a protocol completion event before considering streamed history
complete, and must never silently strip signed/encrypted reasoning. If safe
correction is impossible, retain the candidate and return an actionable harness
error. `upstream_request_sent: true` records dispatch (not proof of provider
receipt); `false` means a local rejection or known pre-dispatch transport
failure.

## Verification

Run the core boundary suite and gateway tests offline (all upstream calls are
mocked) before a paid end-to-end test:

```sh
make check-core
PYTHONPATH=services/gateway python -m unittest discover \
  -s services/gateway/tests -p 'test_error_recovery.py'
PYTHONPATH=services/gateway python -m unittest discover -s services/gateway/tests
```

- `make check-core` exercises all registered inference routes with and without
  model allowlists and with disabled/optional web budgets, asserting rejected
  requests cause no upstream calls or charges; positive cases cover local
  Codex/Claude-style tool histories, SDK loops, configured providers,
  compaction, token counting, embeddings, and local model discovery.
- `test_error_recovery.py` covers failure → correction → continuation, retained
  accounting/work, budget pressure vs. exhaustion, provider errors, transport
  uncertainty, and capability controls.
- `test_command_gateway.py` checks interrupted streams with and without final
  usage, safe failure labels, and unchanged admission behavior; `test_gateway.py`
  covers usage capture after downstream disconnects, signed history round trips,
  and accounting during shutdown. Add each newly observed failure as an offline
  reproduction before running another research experiment.
