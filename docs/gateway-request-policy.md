# Gateway request policy

TypeSafe `systemone` uses the native text/JSON
[Jev contract](integrating-model-access.md#jev-with-chatgpt-subscription-access).
It accepts structured questions, not chat history, and shares the run's simultaneous model request limit and actual-spend ledger. The generation controls below apply
to the corresponding chat/generation APIs.

## Offline checks and output limits

With `model_access.bounded_requests: true`, the gateway's default maximum is
**65,536 output tokens per generation request**, separately from the run's spending limit. Oversized
explicit limits are rejected before generation, not silently truncated. Claude
Code harnesses should set `CLAUDE_CODE_MAX_OUTPUT_TOKENS=64000`. This is a gateway
policy, not the provider model's maximum output capacity. With `bounded_requests: false`
(or absent), the gateway does not insert an output limit or impose this ceiling;
the provider's own limits apply. Capability checks and actual-spend admission
remain enforced in either mode.

Check request fields and output limits without making calls:

```sh
uv run --locked --group gateway python tools/validate-model-request.py \
  --provider claude-subscription --operation messages --request request.json
```

The JSON request must include the selected model. The tool defaults to the
bundled YAML pricing schedule; use `--pricing PATH` for the exact JSON or YAML
schedule installed by your caller. It checks the registered route/operation,
body fields and output limits. Legacy `reservation_tokens` and `reservation_usd`
output fields are estimates for compatibility, not live admission requirements. It does not validate
credentials, live balance, provider eligibility, transport headers or actual
upstream behavior. A strict mock can import `validate_generation` from
`services/gateway/gateway_reservations.py`. Rejected live requests emit a safe
`gateway.model_request_rejected` event without prompt or credential contents.

The gateway accepts a reviewed subset of provider APIs. Every inference route
validates requests **before provider traffic or model admission**. This applies to compiled command runs and standalone gateway configurations,
including compatibility modes without a model allowlist. It does not depend on the harness obeying its own settings.

The submitted container has no direct internet route. Only the trusted gateway
has provider credentials and external network access in command-harness runs.
The gateway source, container environment, pricing catalog and operator credentials
must remain outside the submitted agent's control.

Each `model_access.models` profile selects a registered route through `provider`
and a model. Compilation derives its fixed endpoint and authentication method;
the gateway independently validates the selection at startup. Existing
endpoint-based profiles resolve to the same registered routes for compatibility.
Request validation, model mappings, prices and usage parsers remain trusted.
`DUNGENESS_ACCESS_SELECTION` carries validated choices to the gateway, never
secrets or a replacement registry.

## Arbitrary harnesses, explicit access

`dungeness-command-v1` accepts arbitrary installed programs, SDK loops, subprocesses
and multi-agent systems. A harness can implement its own prompts, local retrieval,
memory, tools and scheduling. It must route model traffic through the gateway and
use the supported inference protocols. Harness support does not grant arbitrary
provider API features.

The run setting:

```yaml
web_search:
  mode: disabled
```

sets the gateway's search and fetch budgets to zero. External web access is
currently disabled for command harnesses even when legacy configuration asks
for `optional`; omitted settings also resolve to `disabled`. Assigned resources
remain available through the internal problem service. Provider-hosted search
and browsing are always rejected in model requests. Client flags such as Codex
`web_search=disabled` are additional defenses, not the enforcement boundary.

## Supported model requests

The authoritative schemas are in
[`gateway_request_policy.py`](../services/gateway/gateway_request_policy.py).
They cover Responses (including ChatGPT compaction), Chat Completions, Anthropic
Messages and token counting, OpenRouter text completions, OpenAI embeddings, and
Google generateContent and streamGenerateContent. Routes retain their native
formats. Google harnesses use the
[native Google protocol](integrating-model-access.md#native-google-protocol).

- Unknown top-level fields and tool-envelope fields are rejected with HTTP 400.
  Unknown protocol beta headers and query controls are also rejected.
- Function tools, custom tools, recursively checked namespaces, local shell and
  patch tools, and the listed Anthropic client tools are supported. OpenAI shell
  requires `environment: {type: local}`. Tool discovery requires
  `execution: client`; discovered definitions receive the same recursive checks.
- Tool names are unrestricted. A local function named `web_search` can search
  bundled documents. Prompt text, JSON schemas and tool arguments are data; the
  policy does not scan them for forbidden words.
- Provider web search/fetch, MCP, file search, hosted shell/code execution,
  browser/computer tools and unreviewed tool types are rejected. So are plugins,
  model fallbacks/presets, `:online` model aliases and remote media references.
- Requests must send explicit history. Provider conversation IDs, previous
  response references and item references are rejected because their hidden
  state cannot be inspected. Local tool calls/results, reasoning and compaction
  history remain supported.
- The current content subset is text and local-tool data. Adding a provider
  feature or content type requires a trusted schema review, not an agent-side
  passthrough option. Pricing restrictions apply separately.
- Inference uses POST. Accepted query markers are `beta=true` on Messages and
  token-counting routes, and `alt=sse` on native Google streaming. Model listings use GET, are served locally from the
  trusted pricing catalog, and are filtered by the run's model allowlist.
- Arbitrary request headers are not forwarded. OpenAI organization/project selection and
  opaque Codex routing/turn-state override headers are not forwarded either.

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

History is validated for the configured provider and API operation, separately
from model, tool, routing and spending controls. OpenRouter Responses reasoning
items support `format` and `signature`; Chat Completions uses `reasoning_details`.
A format identifier is optional, inert metadata: when present it must be a
nonempty string of at most 128 characters, rather than one of a fixed list of
versions. The gateway preserves accepted history, including signatures,
encrypted content, item order and tool associations, without removing fields.
Requests are limited to 8 MiB and 64 levels of JSON nesting.

Google clients replay native `contents` and `parts`, including `thoughtSignature`
and function-call/result associations. The gateway preserves those fields rather
than wrapping them in OpenAI extensions. Signed history uses conservative budget
admission; signature length is not treated as an input-token count. Configured
OpenAI-compatible services retain their existing validated history extensions,
but the Google routes no longer expose that interface.

Unknown history structures fail explicitly with HTTP 400 and the diagnostic code
`conversation_history_rejected`. Diagnostics version 1 adds a structural `path`
(e.g. `input[87].content[1].type`) and a fixed `validation_rule`, such as
`unsupported_content_type` or `unknown_field`. It includes the request ID,
provider/API route, schema version, known item/block types and positions, and
whether the request reached the provider. Unknown field names and type values
are never echoed; unknown fields have only a sorted `field_index`. No prompt,
reasoning, signature, credential or raw rejected body is copied into diagnostics.
These details are retained in the existing `gateway.model_request_rejected`
event and sanitized local/owner diagnostics, not public result descriptions.

Keep the run records and report the request ID and structural diagnostic. Do not
remove reasoning or signatures to work around a rejection, or automatically
restart a paid run. Operators can group reports by route, schema version, rule
and known item/block type before releasing compatibility fixes together.

Streaming preserves accepted protocol history, with credential-echo filtering
and accounting completion barriers. Some protocols request usage metadata; this
is not a byte-for-byte transparent proxy. Clients must retain complete items delivered by
`response.output_item.done`, even when the final response has an empty `output`,
and must not treat unfinished items from an interrupted stream as complete.
Normal output streams immediately; response-completion events and their trailing
usage events wait until accounting settles and the simultaneous request slot is
released. A client can then start its next turn without racing that settlement.
A rejected continuation does not erase earlier accounting or candidates and does
not trigger an automatic provider retry or restart.

Unused optional control fields should be omitted. Unsupported controls require a
reviewed protocol extension; there is no agent-controlled policy bypass.

## OpenRouter account defaults

OpenRouter can enable plugins at the account level. Its **Prevent overrides**
setting can force a plugin even when a request disables it
([provider documentation](https://openrouter.ai/docs/guides/features/plugins)).
Consequently a request filter alone cannot establish inference-only behavior
for an arbitrary OpenRouter account.

Before enabling OpenRouter, the operator must disable account-default server
tools/plugins, including enforced defaults, and keep that configuration in place.
Only then set this in the operator's environment file:

```dotenv
TESTBED_OPENROUTER_INFERENCE_ONLY=1
```

The compiler passes this assertion only to the trusted gateway as
`DUNGENESS_OPENROUTER_INFERENCE_ONLY`. Without it, OpenRouter inference is rejected
before any upstream request. Agents cannot set it in a request or run spec. The
gateway additionally injects `plugins: [{id: web, enabled: false}]`; agent-supplied
plugins are always rejected.

This flag is an operator assertion, not an automated audit of the remote account.
Use a direct provider route or leave OpenRouter disabled if that configuration
cannot be guaranteed. Gateway tests establish request-boundary enforcement; they
cannot attest to a provider's private server implementation.

## Verification

Run:

```sh
make check-core
```

The boundary tests use mock providers. They exercise all registered inference
routes with and without model allowlists and with disabled/optional web budgets,
and assert that rejected requests cause no upstream calls or model charges.
Positive cases cover local Codex/Claude-style tool histories, SDK loops, configured providers, compaction, token counting, embeddings and local model discovery.

## Request lifetime

Each admitted model request has one absolute, monotonic deadline, defaulting to
3,600 seconds. Operators can set `TESTBED_MODEL_REQUEST_TIMEOUT_SECONDS` when
launching compiled runs, or `DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS` for a
standalone gateway. The value must be finite and positive. It is not a harness
request option. Connection establishment is still limited to 30 seconds.
Response headers and body reads use the absolute deadline, without a shorter
read-inactivity cutoff that would interrupt quiet reasoning.

The same deadline covers connection, response headers, body reads, and streaming
drains after a client disconnect or stall. Cleanup allows up to five additional
seconds to close upstream and twenty seconds to reconcile OpenRouter charges.
Expiry records `upstream_request_deadline_exceeded` in the safe failure category;
if streaming headers were already sent, consult retained accounting diagnostics.
Complete usage already received is preserved and settled once. Missing usage or
charges remain unknown and block further model admissions; a timeout is never
assumed to mean free inference. The gateway does not restart research or retry
paid inference automatically. Stopping the local connection cannot guarantee
that a provider stops computation or billing immediately.

Harness SDKs and CLIs should disable automatic transport/stream retries. Let one
recovery layer interpret the gateway's `run_action` and `retryable` receipt.
Wait at least as long as the configured request deadline plus cleanup, or let
the run supervisor stop the harness at its research deadline. A buffering
adapter may withhold even HTTP headers until completion; configure first-byte
and response timeouts accordingly. A client timeout or disconnect is not a
gateway receipt and does not authorize a replacement generation.

## OpenRouter usage and charges

OpenRouter calls record provider-reported `billed_usd`, `billing_source` and
`upstream_request_id` alongside pinned-price `normalized_usd`. The same gateway
code runs locally and in hosted evaluations. Charges come from response
`usage.cost`, or a bounded HTTPS lookup of that exact generation when needed;
shared-key balance deltas are never used for attribution. Lookup credentials stay
inside the gateway, and the generation endpoint is not exposed to the harness.

A missing charge remains unknown and blocks further model admissions. Actual
charges and the existing normalized ceiling both constrain the run; in-flight
requests can still exceed a cap. Other provider routes keep their existing
accounting. Cost records are not proof that a solver-authored local trace is genuine.

### Shared model spending and simultaneous requests

Every agent and subagent in a run shares one spending ledger. By default, at most
**four model requests are simultaneous**, across all providers and models. The
trusted run spec sets `model_access.max_parallel_requests`; this limits upstream
calls, not the number of agents or local computations.

Admission uses actual accounted spending, not estimated input bytes, cache prices
or maximum completion cost. When spending reaches the run budget, no new model
calls start. Already-running calls finish and their complete usage is recorded.
**The budget is an admission cutoff, not a guaranteed maximum provider bill:**
multiple in-flight calls can produce an overrun. With `bounded_requests: true`,
an explicit token cap retains conservative token admission (including in-flight
token holds); it does not reserve dollars. Temporary token pressure queues, while
a request larger than the remaining token allowance is correctable. Without a
token cap, there are no token holds. Missing or unresolved accounting blocks new calls. The ledger persists
spending and pending request IDs across restarts; restarting cannot reset a budget
or erase an unknown charge.

When slots are busy, up to 16 requests wait in FIFO order for at most 30 seconds.
The gateway rechecks spending before dispatch. Queue overflow or wait timeout
returns HTTP 429 with `Retry-After: 1`, `x-should-retry: true`,
`retryable: true`, `run_action: continue`, and `action: retry_with_backoff`.
A queued request that is cancelled or disconnects is removed. Waiting/rejected
requests incur no provider charge and do not consume the model-request count.
The gateway does not replay paid requests automatically.

Model/tool/network restrictions, request-size and duration bounds remain enforced.
Output limits remain opt-in through `model_access.bounded_requests: true`:
`max_output_tokens` defaults to 65,536, and omitted generation limits become up to
16,384. Explicit limits are preserved or rejected, not silently reduced. With
`bounded_requests: false` or absent, neither a default limit nor this ceiling is added. Signed/encrypted history is preserved. Typed System One
calls do not acquire unsupported output-token fields or exclusive dollar holds.

Older specs may retain `bounded_requests` and `request_reservation_usd`. These
fields remain parseable but no longer select cost reservations in this runtime.
`bounded_requests` still controls the opt-in generation limits described above.
Update the actual execution runtime to get this behavior; a documentation or
client-only update does not change an older deployed gateway. Consumers must
account for recorded overrun rather than assuming a strict cash cap. A strict
provider bill limit requires a separate provider-enforced control.

`messages/count_tokens` is rejected before admission with
`model_operation_unsupported`, `run_action: continue` and `upstream_request_sent: false`.
Its token estimate is not a generation usage receipt; no zero-cost accounting is
invented. The probe consumes no model-request allowance and does not block the
next generation request.

## Recovering from a rejected request

A rejected request does **not** automatically end the research run. The gateway
uses an explicit stop list in `gateway_errors.py`. Other errors leave the run
open. Read the recovery fields in `diagnostic` (request/admission errors) or
`error` (provider/transport-bound errors), rather than inferring recovery from
HTTP status alone. Existing error envelopes remain compatible.

| Case | `run_action` | `retryable` | Harness action |
| --- | --- | --- | --- |
| Invalid history, unsupported input or tool, unauthorized model, excessive output limit | `continue` | `false` | Correct the request, then continue the same run. |
| Simultaneous model request wait timed out (`model_concurrency_limit`), queue full (`model_queue_full`), or HTTP capacity full | `continue` | `true` | Honor `Retry-After`; retry with bounded backoff. These refusals were not sent upstream. |
| Connection/pool failure known to occur before dispatch | `continue` | `true` | Retry with bounded backoff. The failed attempt still counts toward the request limit. |
| Provider rate limit or transient failure with settled accounting | `continue` | `true` | Retry with bounded backoff. |
| Actual request/token/spend limit exhausted | `stop` | `false` | Stop inference; save and verify the best candidate. |
| Credentials unavailable, authentication/access denied, or required operator configuration missing | `stop` | `false` | Preserve work and report the safe error/request ID. |
| Unknown charges after dispatch, incomplete accounting, or cancellation | `stop` | `false` | Preserve work; inspect accounting/status. Do not start a paid replacement automatically. |
| Interrupted response with complete accounting | `continue` | `false` | Inspect the partial response; do not replay incomplete history or assume the operation completed. |

`error_schema_version: 1`, `category`, `action`, and `request_id` accompany these
fields. `category` is `run_stopping`, `retryable`, or `correctable`; `run_action`
is the simpler stop/continue decision. `x-should-retry: false` prevents supported
SDKs from blindly retrying permanent request errors.
Temporary admission pressure instead includes `x-should-retry: true` and
`Retry-After: 1`; adapters must still implement bounded retries. Unknown request errors
are nonfatal but **not** permission to resend an unchanged request. Bound all
retries by attempts and the run deadline. The gateway never retries inference
on the harness's behalf.

For native Anthropic API and Claude subscription routes, a complete JSON
`rate_limit_error` rejection before generation settles at zero tokens/credits;
it does not make earlier accounting incomplete. HTTP 429 alone is insufficient:
unknown error bodies, interrupted responses and providers without an explicit
rejection contract still need accounting evidence. A valid numeric provider
`Retry-After` (up to seven days)
is forwarded without shortening it. Honor that cooldown within the run deadline.
An explicit provider `enforced_spend_limit_reached` returns
`provider_usage_limit_reached`, `retryable: false`, and `check_provider_limits`;
waiting a few seconds will not restore that provider allowance. Failed attempts
still count toward the request limit. Already reported usage is always retained.
See [Anthropic errors](https://platform.claude.com/docs/en/api/errors) and
[rate limits](https://platform.claude.com/docs/en/api/rate-limits).

The TypeSafe route also recognizes complete 429/529 message rejections through
its explicit contract; see [Jev recovery](integrating-model-access.md#jev-with-chatgpt-subscription-access).

Current model input is text and supported local-tool history only. **Image,
audio and document input blocks are unsupported**, including locally rendered
PDF pages and inline images. Assigned PDFs can still be read locally: extract
text before constructing model requests. This is ordinary request validation,
not an image-specific stop rule. Nothing is silently removed from conversation
history; signed or encrypted reasoning must remain intact. If safe correction
is impossible, retain the candidate and return an actionable harness error.

A gateway response cannot force an SDK or subprocess to resume. Harness wrappers
must catch request failures and use this contract. Do not treat every HTTP 400
as a fatal research failure, and do not treat every HTTP 429 as retryable.
For streamed responses, HTTP 200 can precede a later interruption. Retained
`gateway.model_recovery_required` events record recovery guidance; clients must
also require a protocol completion event before considering history complete.
`upstream_request_sent: true` records dispatch, not proof of provider receipt;
`false` means a local rejection or a known pre-dispatch transport failure.

### Fast regression loop

Run offline gateway scenarios before a paid end-to-end test:

```sh
PYTHONPATH=services/gateway python -m unittest discover \
  -s services/gateway/tests -p 'test_error_recovery.py'
PYTHONPATH=services/gateway python -m unittest discover -s services/gateway/tests
```

The focused suite exercises failure → correction → successful continuation,
retained accounting/work, budget pressure versus exhaustion, provider errors,
transport uncertainty, and capability controls. All upstream calls are mocked.
The full suite additionally covers signed history round trips and interrupted
streams. Add each newly observed failure as an offline reproduction here before
running another research experiment.

## OpenRouter Claude cache accounting

OpenRouter Chat Completions reports aggregate `cache_write_tokens`, without the
native Anthropic five-minute/one-hour breakdown. For duration-priced Claude
models, the gateway resolves that aggregate using the request's cache TTL:
OpenRouter's documented default is five minutes, and explicit uniform `5m` or
`1h` markers use that duration. The accounting receipt records
`provider_usage_request_cache_ttl` as its basis; provider-reported dollar charges
remain independent of normalized reference credits.

Mixed TTL markers on Chat Completions are rejected before model admission, with
`run_action=continue`. Use one TTL or the assigned OpenRouter Messages route for
mixed durations with native usage buckets. The gateway does not inspect tool
arguments or JSON schemas as cache directives. Native Messages accounting still
requires a valid provider-reported duration breakdown; unknown usage is never
converted into a free call.

Reference: [OpenRouter prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching).
