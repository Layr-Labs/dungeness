# Gateway authentication

The harness sends inference in a supported wire protocol using its assigned
gateway URL and a placeholder credential. The gateway authenticates the upstream
request using operator-owned configuration. Authentication does not translate
the request or choose research settings.

## LLM access routes

The gateway ships built-in and configured access routes. Each describes a service,
protocol, authentication recipe and trusted routing rules. See
[model-access terms](model-access.md) for the distinction between a provider,
service, route, account and credential.

The `provider` field holds the historical route ID, not just the vendor name.
Existing IDs and public interfaces remain unchanged.

| Access route | Existing `provider` ID | Required access material |
| --- | --- | --- |
| OpenAI API — API key | `openai` | OpenAI API key |
| ChatGPT Codex — account access | `openai-chatgpt` | Temporary ChatGPT access token and account ID |
| Anthropic API — API key | `anthropic` | Anthropic API key |
| Claude on Bedrock — native Messages | `amazon-bedrock-claude` | Bedrock API key or host-generated short-term token |
| OpenAI on Bedrock — native Responses | `amazon-bedrock-runtime` | Bedrock API key or host-generated short-term token |
| Claude — account access | `claude-subscription` | Claude access token plus an explicit future expiry |
| OpenRouter API — API key | `openrouter` | OpenRouter API key; models from multiple vendors |
| Gemini API — API key | `google` | Gemini API key |
| Vertex AI — Cloud OAuth | `google-vertex` | Cloud access token, actual expiry and project ID |
| xAI API — API key | `xai` | xAI API key |
| TypeSafe Jev — API key | `typesafe` | TypeSafe API key |

These names describe access mechanisms. Account entitlement and upstream billing
still determine which models and balances are available.
See [Google route setup](integrating-model-access.md#installed-google-routes)
for the private input names and supported models.
See [Grok API setup](integrating-model-access.md#grok-api-access) for `xai`.
See [Jev with ChatGPT](integrating-model-access.md#jev-with-chatgpt-subscription-access)
for the mixed-model configuration and TypeSafe private input.
See [Bedrock setup](integrating-model-access.md#local-aws-bedrock-setup)
for the native Messages/Responses routes and private credential input.

ChatGPT subscription access remains supported through `openai-chatgpt`.
Operators add compatible routes to the trusted
[model-access.json registry](../services/gateway/model-access.json); harnesses
cannot register arbitrary upstream destinations. Each hosted command run is
restricted to its declared provider/model allowlist. The configuration field
remains named `provider` for compatibility.

[`services/gateway/model-access.json`](../services/gateway/model-access.json) holds
all maintained route definitions. `model_access.py` loads that validated data;
an optional legacy `providers.json` is translated into the same registry. Conflicting
IDs, HTTP aliases or endpoint-variable names are rejected. The compiler
reads each route's credential requirements from its authentication recipe;
the gateway uses the same definition for the destination, operations, model
mapping, and usage parser. The registry contains names and recipes, never secret
values. Public provider IDs, gateway URLs, and credential input names are unchanged.

Destinations are fixed by that registry. Legacy `*_UPSTREAM_BASE_URL` settings
(including `CHATGPT_UPSTREAM_BASE_URL`) are accepted only when they match the
registered URL, with an optional trailing slash. A different value prevents gateway startup before credential use or provider
traffic. Compiled Compose settings use the registered default when unset or
empty; an explicitly empty setting passed directly to a standalone gateway is
rejected. Compiled runs pass only the selected routes' settings through for
validation; requests always use the registry URL. Before upgrading a deployment,
check its endpoint settings and remove obsolete overrides. A supported alternate
destination requires a reviewed registry change, not a run parameter or proxy URL.

The Mac runtime's operator-configured `DUNGENESS_MODEL_HTTPS_PROXY` is unchanged:
it is an HTTP CONNECT transport for a TLS connection to the fixed provider.
Certificate verification and redirect rejection remain enabled. It does not
select a replacement model API endpoint.

## Authentication recipes

The [integration guide](integrating-model-access.md) explains the shared
`credential_requirements` / `prepare_credentials` interface and the separate
instructions for solver harnesses. `dungeness providers --details` describes
required inputs without reading credentials.

`services/gateway/gateway_auth.py` resolves authentication recipes. Recipes
specify headers whose values come from a credential name, a field in a
credential JSON file, or a fixed value. An optional expiry source is checked
before request admission when the recipe declares one. ChatGPT's current recipe
has no expiry field: the caller must provide valid access, and upstream rejection
stops the run's model access. The resolver has no provider-name branches and does
not use billing status to choose an authentication mechanism.

Recipes live beside the endpoints in `model-access.json`; they contain input
names and field paths, never credentials.
They preserve the existing operator input names. The launcher reads those
inputs from the run's env file (taking precedence over host values) and stages
only the required credentials in a private JSON file. Generated containers never
receive API keys or account metadata as environment-variable values.
For newly compiled runs, the same resolver stages ChatGPT's access token and
account ID in a separate private file. It copies only recipe-selected fields;
refresh tokens and unrelated login metadata are omitted. The original login
file stays unchanged.
A missing, malformed, or incomplete credential file fails closed. Caller-supplied
bearer tokens are never used to authenticate upstream requests.

Both file-based paths require a regular file with no group/other permission bits
and exactly one hard link. Symlinks and special files are rejected, and JSON is
limited to 128 KiB. This applies to nested ChatGPT token documents as well as flat
credential maps. Standalone integrations using broadly readable files must set
`chmod 600` on the actual credential file and supply its direct path; an invalid
configured file never falls back to another identity. Compiled runs already stage
private files.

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

This is a fragment of a complete trusted route. Use distinct credential names
for different accounts/routes. Operators supply the corresponding
`TESTBED_EXAMPLE_API_KEY_ACCOUNT` variable; the launcher stages its value only
for the gateway, for a run that permits this provider. These fields are not a new
solver-controlled credential-grant format.

Session recipes declare an `expires_at` selector alongside `headers`. Legacy
session-token profiles keep their existing `*_EXPIRES_AT` value. Credential
expiry does not trigger an API-key fallback or an automatic login/refresh.
OpenRSI's local login readers remain responsible for extracting temporary
access from provider login files.

Trusted authentication headers override any allowed client metadata. Destinations
remain operator-controlled, redirects are not followed, and unknown providers
cannot borrow the default provider's credentials. The gateway does not log
resolved authentication values.

Usage parsing, pricing, allowed models, request restrictions, and budget
enforcement remain separate from authentication. Streaming requests still
request usage where required. The harness owns reasoning preferences.

This registry refactor adds no credential discovery, subscription login, vault,
or execution backend. Local private-file staging remains in place. Subscription
eligibility and actual provider billing are not inferred from a credential's
format or the route's name; the existing experiment-accounting behavior is kept.

## External web access

Exa search and fetch are disabled. Both `/web/search` and `/web/fetch` return
HTTP 410 with `external_web_disabled`, regardless of supplied keys or budgets.
Generated runs set search/fetch budgets to zero and never forward `EXA_API_KEY`.
There is no outbound Exa implementation in the gateway. Assigned problem
descriptions and assigned resources remain available.

## Credential non-disclosure and container boundary

The gateway has no credential-read, environment-dump or arbitrary-file endpoint.
It substitutes credentials only on fixed upstream routes. Hosted command runs
require an explicit nonempty provider/model allowlist; missing or malformed
configuration prevents startup. Existing local compatibility modes without that
requirement are not the hosted command configuration.

Provider HTTP errors return a fixed code, request ID, upstream status and
retryability instead of the provider's raw error message or headers. Successful
response bodies and retained response traces redact literal credential values,
including JSON-escaped and URL-escaped forms. Streaming filtering handles values
split across transport chunks. Credential-file values, including account metadata
and ID tokens, are included in this filter. Unknown usage still blocks further
model admission; redaction does not authorize a zero-cost receipt.

This is protection against accidental credential echo, not a proof against all
exfiltration. It cannot recognize every transformation, partial disclosure or
credential reconstructed across separate semantic messages. A compromised gateway
process or trusted upstream remains outside this guarantee. No submitted harness
should receive the gateway's credential mount or real-key environment variables.

Generated gateway containers use a read-only root, no Linux capabilities,
`no-new-privileges`, a 1 GiB memory limit, 128-process limit and two-CPU ceiling.
Only the usage volume is persistent and writable; `/tmp` is a bounded 128 MiB
tmpfs for task-file spooling. Credential files remain read-only. These settings
apply to the gateway, not the agent's writable workspace or evaluator containers.
Every gateway retains the invoking UID/GID so private 0600 credential mounts
remain readable without granting extra capabilities. Accounting directories are
0700; the event token, canonical ledger and summary are 0600. Trusted scorer
fallback writes retain those permissions and the pre-created ledger's ownership.

The launcher stages API keys and configured-provider authentication metadata
in a 0600 JSON file inside a 0700 directory. Linux uses
`/dev/shm` when available; other local platforms use a private temporary directory.
Only the gateway receives the read-only mount. The staged file and its containing
directory are outside run records and retained renders. Harbor receives a
sanitized environment and an empty env file, never the original credential file.
Missing or malformed staged credentials fail closed, without environment fallback.
Standalone gateway fixtures still support environment authentication; generated
Dungeness runs always select the file path.

Staged files are removed after container teardown on completion, failure,
Ctrl-C and SIGTERM cancellation. SIGKILL or host failure cannot run cleanup;
operators should clear abandoned private staging directories after confirming
their runs have stopped. The caller's original credential inputs are not deleted.
ChatGPT keeps its existing input name and read-only gateway mount; newly compiled
runs mount the resolver's private snapshot. Earlier renders without file-input
metadata retain their original mount behavior until recompiled. This does not
protect credentials from the trusted gateway process, host root or Docker-daemon
administrators, who can read mounted files.

Requests are limited to 32 MiB and 30 seconds to receive their body, with eight
active non-probe requests. Health, status and metrics accept at most 1 KiB bodies.
Provider responses are bounded at 64 MiB; the stream relay has bounded queue
entries and stops waiting on a stalled client after 30 seconds. Disconnected
clients do not suppress provider-usage collection. Oversized or interrupted
responses without usage leave accounting unknown, never assumed free.

Regression tests run in the normal offline suite. The additional Docker smoke
check uses synthetic credentials and a local mock provider, never real model
access:

```sh
python3 script/check-gateway-isolation.py  # add --sudo if Docker requires it
```

It verifies synthetic inference on four built-in access routes, absence of
credentials from Docker's environment, usage records, credential redaction,
read-only root and credential mounts, private accounting permissions,
temporary-file spooling, dropped capabilities and
`no-new-privileges`. CI runs this check on pushes and pull requests.

## Claude session route

`claude-subscription` uses the same restricted Anthropic Messages protocol as the
API-key route. Its fixed origin is `https://api.anthropic.com/v1`. It stages
`TESTBED_CLAUDE_ACCESS_TOKEN` and `TESTBED_CLAUDE_ACCESS_TOKEN_EXPIRES_AT` into the
private gateway credential file; neither value is exposed in the harness container
or Docker environment metadata. Expiry is checked before request admission.
No refresh/account endpoints or API-key fallback are available.

The gateway preserves accepted conversation history and does not insert an
official client identity. Request policy and generation limits may add a default
output allowance; response filtering removes literal credential echoes. The harness is responsible for its client and protocol headers.
Reported cache/input/output usage is normalized with the run's pinned reference
prices; subscription billing is not reported as a cash API charge. Supply a pricing
entry for this access route explicitly; historical pricing files are unchanged.

Synthetic streaming, expiry and no-fallback tests cover the route. A consumer
must separately qualify its packaged runtime and account access; these tests do
not establish that a deployed service uses this revision.
