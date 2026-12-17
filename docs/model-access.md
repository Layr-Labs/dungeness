# Model access: routes, authentication, and credential boundaries

Use **access route** for a supported way to call a model service. Describe the
service and authentication method explicitly: **OpenAI API — API key** or
**ChatGPT Codex — account access**. A vendor name alone does not identify the
route.

Select **access route + model** for a run. The configuration field `provider`
holds the historical route ID (such as `openai`); existing IDs and public
interfaces remain unchanged. Dungeness derives the fixed upstream endpoint and
authentication method from the route. In prose, **provider** means the
organization operating the upstream service.

The harness sends inference in a supported wire protocol using its assigned
gateway URL and a placeholder credential. The gateway authenticates the upstream
request using operator-owned configuration. Authentication does not translate
the request or choose research settings.

## Terms

| Term | Meaning |
| --- | --- |
| Model | The model requested through an access route, including any trusted alias mapping. |
| Harness | The agent program making requests: its loop, prompts, tools and memory. |
| Provider | The organization operating the upstream service (such as OpenAI, Anthropic or Google). An aggregator may serve models from other organizations. |
| Service | The particular upstream product or API, such as the OpenAI API or ChatGPT Codex backend. |
| Access route | A supported service, protocol, authentication recipe and trusted routing rules. The registry also associates model mappings and usage interpretation with it. |
| Protocol | The request, response, streaming and tool-call format understood by both sides. |
| Account | The upstream identity whose access or quota is used. Project or organization context may further select resources or billing. |
| Credential | Authorization material, such as an API key or access token. Protect credential documents as secrets even when they also contain public account metadata. |
| Credential source | Where the trusted runtime obtains credentials: for example, a selected local login file, keychain entry or supplied key. |
| Credential resolver | Code that obtains credentials from the selected source, validates required fields and prepares them privately for a run. |
| Authentication recipe | Trusted instructions for applying credentials to an upstream request, such as an authorization header and required account metadata. |
| Usage policy | Rules for measuring usage, applying reference prices and enforcing run budgets. |
| Gateway | The trusted component that mediates model requests, applies authentication and enforces the run's access and usage policies. |

These are responsibilities and data, not separately deployed services. A
credential resolver does not always read a local login; a hosted store could be
another source in a future implementation (this document does not add one).

```text
Run selects: harness + model + access route + account/source + limits

Credential source -> resolver -> private run credentials
                                         |
Harness -> gateway (route + authentication recipe + usage policy) -> service
```

This is a conceptual flow, not a new run-spec schema. Real credentials belong to
the trusted side of the run. Account entitlement, upstream billing and
normalized experiment cost are distinct: an access route does not guarantee a
subscription plan or model entitlement, and the usage policy records reference
cost separately from actual charges.

A complete research run also has a problem and evaluator, execution environment,
resource limits and evidence. Those belong to the run contract rather than the
credential resolver. Model access alone does not establish execution attestation
or prove which model the upstream actually executed.

## LLM access routes

The gateway ships built-in and configured access routes in
[`services/gateway/model-access.json`](../services/gateway/model-access.json).

| Access route | `provider` ID | Required access material |
| --- | --- | --- |
| OpenAI API — API key | `openai` | OpenAI API key |
| ChatGPT Codex — account access | `openai-chatgpt` | Temporary ChatGPT access token and account ID |
| OpenAI OAuth — local package account subscription | `openai-oauth` | OpenAI OAuth access token and expiry |
| Anthropic API — API key | `anthropic` | Anthropic API key |
| Claude on Bedrock — native Messages | `amazon-bedrock-claude` | Bedrock API key or host-generated short-term token |
| OpenAI on Bedrock — native Responses | `amazon-bedrock-runtime` | Bedrock API key or host-generated short-term token |
| Claude — account access | `claude-subscription` | Claude access token plus an explicit future expiry |
| OpenRouter API — API key | `openrouter` | OpenRouter API key; models from multiple vendors |
| Gemini API — API key | `google` | Gemini API key |
| Vertex AI — Cloud OAuth | `google-vertex` | Cloud access token, actual expiry and project ID |
| xAI API — API key | `xai` | xAI API key |
| TypeSafe Jev — API key | `typesafe` | TypeSafe API key |

Route setup guides live in
[integrating model access](integrating-model-access.md):
[Google routes](integrating-model-access.md#installed-google-routes),
[Grok API](integrating-model-access.md#grok-api-access),
[Jev with ChatGPT](integrating-model-access.md#jev-with-chatgpt-subscription-access),
and [local AWS Bedrock](integrating-model-access.md#local-aws-bedrock-setup).

Run `./dungeness providers --details` to inspect route IDs, endpoints,
authentication methods, models and required credential inputs without reading
credentials. Discovery establishes implementation availability only: it does not
test an account, perform inference or establish attested-run support.

`model_access.py` loads the validated registry from `model-access.json` and
translates an optional legacy `providers.json` into the same registry.
Conflicting IDs, HTTP aliases or endpoint-variable names are rejected. The
compiler reads each route's credential requirements from its authentication
recipe; the gateway uses the same definition for destination, operations, model
mapping and usage parser. The registry contains names and recipes, never secret
values. Operators add compatible routes in `model-access.json`; harnesses cannot
register arbitrary upstream destinations, and each hosted command run is
restricted to its declared provider/model allowlist.

Destinations are fixed by the registry. Legacy `*_UPSTREAM_BASE_URL` settings
(including `CHATGPT_UPSTREAM_BASE_URL`) are accepted only when they match the
registered URL, with an optional trailing slash; any other value prevents
gateway startup before credential use or provider traffic. Compiled Compose
settings use the registered default when unset or empty; an explicitly empty
setting passed directly to a standalone gateway is rejected. Compiled runs pass
only the selected routes' settings through for validation, and requests always
use the registry URL. Remove obsolete endpoint overrides before upgrading a
deployment; an alternate destination requires a reviewed registry change, not a
run parameter or proxy URL.

The Mac runtime's operator-configured `DUNGENESS_MODEL_HTTPS_PROXY` is an HTTP
CONNECT transport for a TLS connection to the fixed provider. Certificate
verification and redirect rejection remain enabled; it does not select a
replacement model API endpoint.

## Account and subscription access

An access route selects how the gateway authenticates; an account determines
entitlement and upstream quota. A route appearing in `dungeness providers` does
not establish that an account can use every model or that a hosted platform
accepts that route. Login and refresh belong to the trusted caller, outside the
harness.

| Route (`provider`) | Private caller input | Protocol |
| --- | --- | --- |
| `openai-chatgpt` | `DUNGENESS_CODEX_AUTH_FILE`: private JSON with `tokens.access_token` and `tokens.account_id` | Responses and compaction |
| `openai-oauth` | `TESTBED_OPENAI_OAUTH_ACCESS_TOKEN` and `TESTBED_OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT` | Streaming Responses |
| `claude-subscription` | `TESTBED_CLAUDE_ACCESS_TOKEN` and `TESTBED_CLAUDE_ACCESS_TOKEN_EXPIRES_AT` | Messages and token counting |

Use the actual expiry supplied by the login flow; do not invent a future expiry
to pass validation. Expiry is checked only where the recipe declares it.
The Codex account recipe has no expiry field: the caller supplies valid access and
upstream authentication errors stop model access. No route silently refreshes,
chooses another account or falls back to an API key.

Google access uses `google` (Gemini API key) and `google-vertex` (Cloud OAuth);
both use API billing, and Google subscription access is not supported. See
[Google routes](integrating-model-access.md#installed-google-routes).

### OpenAI OAuth route

Use `openai-oauth` as the sole provider with `gpt-6.2-sol` in a local
`dungeness run-package` spec. Supply the OpenAI account subscription token and
its ISO 8601 expiry through the package runner's private credential inputs. The
gateway sends at most one request to `https://api.openai.com/v1/responses`.
Supply `stream: true`, `store: false` and an explicit array of text messages.
Use `instructions` or a developer message for guidance.

Use the supplied `OPENAI_BASE_URL` and `OPENAI_API_KEY` in the harness. The key
authenticates the harness to this run's gateway. Only the gateway can read the
OpenAI OAuth bearer. The harness stays on the internal network, and the gateway
uses a separate egress network created for the run.

The route records normalized reference costs for comparison. OpenAI accounts for
the request against the user's OpenAI account subscription. An in-flight
response can exceed the reference budget because this endpoint does not accept
`max_output_tokens`.
[Responses API preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)

### Claude session route

`claude-subscription` uses the same restricted Anthropic Messages protocol as
`anthropic`, with fixed origin `https://api.anthropic.com/v1`. It stages
`TESTBED_CLAUDE_ACCESS_TOKEN` and `TESTBED_CLAUDE_ACCESS_TOKEN_EXPIRES_AT` into
the private gateway credential file and checks expiry before request admission.
No refresh/account endpoints or API-key fallback are available.

The gateway preserves accepted conversation history and does not insert an
official client identity. Request policy and generation limits may add a default
output allowance; response filtering removes literal credential echoes. The
harness owns its client and protocol headers.

### Reference accounting and qualification

The bundled [pricing schedule](../services/gateway/pricing.yaml) defines
supported route/model combinations and normalized comparison rates. A caller may
install another reviewed, pinned schedule (and must record the schedule used
with the run). Supply a pricing entry for `claude-subscription` explicitly;
historical pricing files are unchanged. A normalized dollar budget is not a
subscription cash bill or a guarantee about remaining upstream allowance.

Synthetic tests cover protocol compatibility, streaming, expiry, no fallback,
accounting and credential exclusion. Live account validation and qualification
of the packaged runtime remain separate checks; synthetic success alone proves
neither. Remote credential handling and platform approval rules are separate
from this local runtime contract.

## Authentication recipes

[`services/gateway/gateway_auth.py`](../services/gateway/gateway_auth.py)
resolves authentication recipes from `model-access.json` without provider-name
branches or billing-status checks. Recipes specify headers whose values come
from a credential name, a field path in a credential JSON file, or a fixed
literal value, plus an optional `expires_at` selector checked before request
admission.

Recipes preserve existing operator input names and contain names/paths only,
never secrets. The launcher reads inputs from the run's env file (taking
precedence over host values) and stages only required credentials into a private
JSON file. Generated containers never receive API keys or account metadata as
environment-variable values. For newly compiled runs, the resolver stages
ChatGPT's access token and account ID in a separate private file, copying only
recipe-selected fields; refresh tokens and unrelated login metadata are omitted,
and the original login file stays unchanged. A missing, malformed or incomplete
credential file fails closed. Caller-supplied bearer tokens never authenticate
upstream requests.

Both file-based paths require a regular file with no group/other permission bits
(`0600`), exactly one hard link, no symlinks or special files, and JSON at most
128 KiB (covering both nested ChatGPT token documents and flat credential maps).
Standalone integrations must `chmod 600` the credential file and supply its
direct path; an invalid configured file never falls back to another identity.

Authentication recipes can supply additional account metadata:

```json
{
  "authentication": {
    "sources": [{
      "headers": {
        "x-api-key": {"env": "EXAMPLE_API_KEY"},
        "account-id": {"env": "EXAMPLE_API_KEY_ACCOUNT"}
      }
    }]
  }
}
```

Use distinct credential names for different accounts or routes. Operators supply
`TESTBED_EXAMPLE_API_KEY_ACCOUNT`; the launcher stages it only for the gateway
on runs permitting that route. These fields are not a solver-controlled
credential-grant format.

Session recipes declare `expires_at` alongside `headers`; legacy session-token
profiles keep their `*_EXPIRES_AT` variable. Expiry does not trigger an API-key
fallback or automatic login/refresh. OpenRSI's local login readers remain
responsible for extracting temporary access from provider login files.

Trusted authentication headers override any allowed client metadata.
Destinations remain operator-controlled, redirects are not followed, unknown
providers cannot borrow the default provider's credentials, and the gateway does
not log resolved authentication values. Usage parsing, pricing, allowed models,
request restrictions and budget enforcement remain separate from authentication;
streaming requests still request usage where required, and the harness owns
reasoning preferences. Subscription eligibility and actual provider billing are
not inferred from a credential's format or route name.

See [integrating model access](integrating-model-access.md) for the
`credential_requirements` / `prepare_credentials` launcher API and solver
harness handoff.

## External web access

Exa search and fetch are disabled. `/web/search` and `/web/fetch` return HTTP
410 with `external_web_disabled`, regardless of supplied keys or budgets.
Generated runs set search/fetch budgets to zero and never forward `EXA_API_KEY`.
There is no outbound Exa implementation in the gateway; assigned problem
descriptions and resources remain available.

## Credential non-disclosure and container boundary

The gateway has no credential-read, environment-dump or arbitrary-file endpoint,
and substitutes credentials only on fixed upstream routes. Hosted command runs
require an explicit nonempty provider/model allowlist; missing or malformed
configuration prevents startup (local compatibility modes without that
requirement are not the hosted command configuration).

Provider HTTP errors return a fixed code, request ID, upstream status and
retryability instead of raw provider error messages or headers. Successful
response bodies and retained response traces redact literal credential values,
including JSON-escaped and URL-escaped forms. Streaming filtering handles values
split across transport chunks, and credential-file values (including account
metadata and ID tokens) are included. Unknown usage still blocks further model
admission; redaction does not authorize a zero-cost receipt.

This protects against accidental credential echo, not all exfiltration. It
cannot recognize every transformation, partial disclosure or credential
reconstructed across messages, and a compromised gateway process, trusted
upstream, host root or Docker-daemon administrator remains outside this
guarantee. No submitted harness should receive the gateway's credential mount or
real-key environment variables.

Generated gateway containers use a read-only root, no Linux capabilities,
`no-new-privileges`, a 1 GiB memory limit, 128-process limit and two-CPU
ceiling. Only the usage volume is persistent and writable; `/tmp` is a bounded
128 MiB tmpfs for task-file spooling. Credential files remain read-only. These
settings apply to the gateway, not the agent's writable workspace or evaluator
containers. Every gateway retains the invoking UID/GID so 0600 credential mounts
stay readable without extra capabilities. Accounting directories (including `usage/passing-candidates/`) are 0700; the
event token, canonical ledger, summary, retained passing-candidate snapshots and
locked JSONL appends are 0600 (refusing symlinks and extra hard links), and
`usage/` is mounted only in the gateway — never in `main`, `problem` or the
stateless `dev-scorer`.

The launcher stages API keys and configured-provider authentication metadata in
a 0600 JSON file inside a 0700 directory (`/dev/shm` on Linux when available; a
private temporary directory on other local platforms). Only the gateway receives
the read-only mount, and staged files stay outside run records and retained
renders. Harbor receives a sanitized environment and an empty env file, never
the original credential file. Missing or malformed staged credentials fail
closed without environment fallback (standalone gateway fixtures still support
environment authentication; generated runs always select the file path).

Staged files are removed after container teardown on completion, failure, Ctrl-C
and SIGTERM cancellation. SIGKILL or host failure cannot run cleanup; operators
should clear abandoned private staging directories after confirming runs have
stopped. The caller's original credential inputs are not deleted. ChatGPT keeps
its existing input name and read-only gateway mount; newly compiled runs mount
the resolver's private snapshot (earlier renders without file-input metadata
retain their original mount behavior until recompiled).

Requests are limited to 32 MiB and 30 seconds to receive their body, with 24
active non-probe requests (`MAX_ACTIVE_REQUESTS`) and a separate 48-request pool
(`MAX_ACTIVE_EVALUATOR_REQUESTS`) for `/evaluator/score` (whose candidate payload
is also bounded by `DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES`, default 16 MiB,
ceiling 32 MiB). Probe endpoints (`/healthz`, `/status`, `/metrics` and
`/evaluator/status`) are exempt from active-request pools and accept at most
1 KiB bodies. Provider responses are bounded at 64 MiB; the stream relay has bounded
queue entries and stops waiting on a stalled client after 30 seconds.
Disconnected clients do not suppress provider-usage collection. Oversized or
interrupted responses without usage leave accounting unknown, never assumed
free.

Offline regression tests cover these controls. The additional Docker smoke check
uses synthetic credentials and a local mock provider, never real model access:

```sh
python3 script/check-gateway-isolation.py  # add --sudo if Docker requires it
```

It verifies synthetic inference on nine built-in access routes, absence of
credentials from Docker's environment, usage records, credential redaction,
read-only root and credential mounts, private accounting permissions,
temporary-file spooling, dropped capabilities and `no-new-privileges`. CI runs
this check on pushes and pull requests.
