# Integrating model access

For a coding agent building a solver harness, start with the harness section
below. Credential preparation belongs to the trusted launcher running outside
the harness. See [model access](model-access.md) for terminology, the
[access-route table](model-access.md#llm-access-routes), authentication recipes
and [credential boundaries](model-access.md#credential-non-disclosure-and-container-boundary).

## Building or adapting a solver harness

1. Read the `models` entries in the JSON file named by `DUNGENESS_TASK`. Use each
   selected model's `provider` (historical access-route ID), `request_model`,
   `api` and assigned `base_url`. Match the client's protocol to `api`.
2. Configure the client to call that gateway URL using the placeholder `testbed`
   credential. Real account credentials, login files and account discovery
   belong outside the harness; do not copy them into its source or image.
3. Preserve streaming usage and tool history. Handle the gateway's structured
   [recovery responses](command-harness.md#required-request-error-handling):
   stop when instructed, retry with bounded backoff when permitted, and correct
   rejected requests before resending. Preserve the best evaluated candidate.
4. Test a complete tool-call turn, recovery and cancellation using synthetic
   upstream responses. Verify the actual harness wrapper, not only the gateway;
   model discovery or a successful text response alone is insufficient.

The [command-harness contract](command-harness.md) documents the task file,
execution entrypoint and evaluator interface. The harness owns its agent loop;
choosing an access route does not select Codex, Claude Code or another harness.

Short handoff prompt for a coding agent:

> Integrate this harness with Dungeness's command-harness contract. Read the
> selected models and gateway URLs from DUNGENESS_TASK; use the declared protocol,
> requested model and placeholder testbed credential. Keep real credentials and
> login discovery outside the harness. Implement the documented gateway recovery
> responses and preserve evaluated candidates. Test tool history, retry, stop
> and cancellation with synthetic responses. Report the tested access routes,
> protocol limitations and remaining live checks.

## Selecting models

Select an **access route + model** in each `model_access.models` entry. The
`provider` field holds the route ID; Dungeness derives the fixed upstream
endpoint, authentication method, model mappings and prices from that route. Run
`./dungeness providers --details` to inspect installed routes, endpoints, models
and required credential inputs. Never put credentials in the run specification
or harness.

```yaml
model_access:
  models:
    - provider: claude-subscription
      upstream_id: anthropic/claude-opus-5
      request_model: claude-opus-5
      api: anthropic-messages
      name_format: request
```

<a id="choosing-an-endpoint-and-authentication-for-a-run"></a>
<details>
<summary>Compatibility with existing endpoint-based configurations</summary>

Existing model profiles with `endpoint` and `authentication` remain supported.
The pair must resolve to exactly one registered route; an explicit `provider`
must agree. URLs match exactly, including scheme and base path. Unknown or
ambiguous choices fail without fallback. This form selects the same route and
does not allow custom destinations, headers, prices or usage parsers. Use
`provider` + model for new configurations.

</details>

Model names here are examples. Maintained protocols and endpoints live in
[`services/gateway/model-access.json`](../services/gateway/model-access.json),
and exact `provider`, `upstream_id`, `request_models` and reference rates live
in [`services/gateway/pricing.yaml`](../services/gateway/pricing.yaml) (a caller
may install its own reviewed schedule).

For OpenAI/ChatGPT coding harnesses, use Responses and preserve tool and
encrypted reasoning history. Follow the
[request policy](gateway-request-policy.md#thinking-controls) for thinking
options and signature handling, pass the model's supported effort on each
request, and keep the full assistant history when returning locally executed
tool results. Adding a model requires qualifying the caller's catalog and
packaged runtime together; a selector change alone is insufficient.

### Jev with ChatGPT subscription access

A local command harness can use Jev for structured decisions and a ChatGPT model
for coding in the same run:

```yaml
model_access:
  models:
    - provider: openai-chatgpt
      upstream_id: openai/gpt-6-astra
      request_model: gpt-6-astra
      api: openai-responses
      name_format: request
    - provider: typesafe
      upstream_id: typesafe/jev-1.14.0
      request_model: jev-1.14.0
      api: typesafe-systemone
      name_format: request
  max_parallel_requests: 4
```

The trusted launcher supplies `DUNGENESS_CODEX_AUTH_FILE` for ChatGPT and
`TESTBED_TYPESAFE_API_KEY` through its private env file for Jev. A ChatGPT
subscription does not cover TypeSafe charges; both routes share the run's
normalized comparison budget, and ChatGPT usage is not reported as a cash API
bill.

The harness owns model selection (stock coding agents do not automatically call
Jev when a second model is declared). Read assigned models from `DUNGENESS_TASK`
and send Jev requests to `base_url + "/systemone"`:

```python
import json, os, urllib.request

task = json.load(open(os.environ["DUNGENESS_TASK"]))
jev = next(model for model in task["models"] if model["api"] == "typesafe-systemone")
body = {"model": jev["request_model"], "state": "Candidate result: 42",
        "questions": {"promising": {"type": "noul",
                                    "instructions": "Does the candidate match forty-two?"}}}
request = urllib.request.Request(
    jev["base_url"] + "/systemone", data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json", "Authorization": "Bearer testbed"})
with urllib.request.urlopen(request, timeout=60) as response:
    answers = json.load(response)["answers"]
```

Use the other task entry's Responses URL for coding calls, and implement the
[gateway recovery contract](command-harness.md#required-request-error-handling).
Jev's answer is research feedback, not the problem's trusted evaluator result.

- **Supported**: native text/JSON `state` and Choice, Score and Noul questions
  on pinned `jev-1.14.0`. Ordinary gateway 8 MiB request and response/deadline
  limits apply.
- **Unavailable**: mutable aliases, images/Box, experimental long context,
  streaming and hosted tools.
- **Accounting**: TypeSafe reports billable input tokens and free output tokens;
  reference price is $0.042 per million input tokens (checked 2026-12-04 against
  [pricing](https://typesafe.ai/pricing) and the
  [System One API](https://docs.typesafe.ai/api/system-one)). Output tokens
  remain in usage records. Jev shares the same actual-spend cutoff and
  simultaneous request slots as chat models without reserving the whole
  remaining budget, and no unsupported `max_tokens` field is inserted. In-flight
  calls can overshoot the run budget; missing accounting blocks further calls.
- **Errors**: the TypeSafe error contract recognizes complete JSON rate-limit
  (429) and overload (529) rejections with a supported `message`, `error`, or
  `detail` envelope (following TypeSafe's
  [documented rejection statuses](https://docs.typesafe.ai/api/errors)). These
  settle at zero usage and return `run_action: continue`, `retryable: true`, and
  a bounded numeric `Retry-After` when provided; the harness retries with
  backoff within its deadline (the gateway never retries). Already reported
  usage is always charged; successful responses without usage, malformed
  receipts, interrupted responses and unrecognized errors stop further calls on
  both routes as incomplete accounting.

Offline tests cover native requests, credential separation, mixed-route
accounting, rejection and budget contention. Live TypeSafe/ChatGPT account
access and consuming platforms' pinned runtime upgrades require separate
qualification.

### Grok API access

```yaml
model_access:
  models:
    - provider: xai
      upstream_id: x-ai/grok-4.7
      request_model: grok-4.7
      api: openai-responses
      name_format: request
```

The trusted launcher supplies `TESTBED_XAI_API_KEY` through its private env
file; the gateway sends it as a bearer token to `https://api.x.ai/v1`. Use a
Responses-compatible client (or Chat Completions via `api: openai-chat`) with
no protocol translation.

Use Grok's supported reasoning effort (`low`, `medium`, `high` or `xhigh`),
replay native reasoning items (including `encrypted_content`) and local function
results unchanged, and pass `store: false` with explicit conversation history.
Remote conversation retrieval and provider-hosted tools (X search, web search,
code execution) are unavailable. See the
[Grok developer guide](https://docs.x.ai/developers/grok-4-7).

Pinned OpenRouter reference rates meter input, cached input and output
(including reasoning), with the long-context tier starting at 200,000 input
tokens. The provider's `cost_in_usd_ticks` stays in the retained native response
and is not interpreted as `billed_usd`. This route uses an API key (not a Grok
subscription) and does not enable a hosted platform's funding policy or qualify
an attested release.

The [API terms](https://x.ai/legal/terms-of-service-enterprise) permit product
integrations subject to their conditions and the
[acceptable-use policy](https://x.ai/legal/acceptable-use-policy), which
restricts using the service or outputs to develop competing models or products;
route availability does not establish that every research use is permitted.

### Local AWS Bedrock setup

AWS tools manage account login, permissions and token renewal on your machine;
Dungeness consumes explicitly supplied access without discovering AWS accounts,
choosing a profile, logging in, refreshing tokens or changing IAM permissions.
A solver agent should ask which account/profile, region and model to use before
preparing access.

Both built-in routes use fixed US East (N. Virginia) endpoints:

| Route | Protocol | Endpoint |
| --- | --- | --- |
| `amazon-bedrock-claude` | Anthropic Messages | `https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1` |
| `amazon-bedrock-runtime` | OpenAI Responses | `https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1` |

First run `./dungeness providers --details`. If your runtime lacks the matching
Bedrock route and priced model, stop setup and report missing runtime support:
do not redirect an Anthropic/OpenAI URL to Bedrock, give AWS credentials to the
harness, fall back to another paid route, or patch an older installation's
registry (route, reference prices and error recovery must be updated together).

For a runtime that provides the required route:

1. Choose an existing AWS profile explicitly (`aws configure list-profiles`
   lists profile names without credentials). For IAM Identity Center, sign in
   with `aws sso login --profile YOUR_PROFILE` (see
   [AWS's setup guide](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html)).
   Authentication does not prove model access.
2. Confirm the route's fixed region, API and exact model ID against your AWS
   access. For Claude, AWS documents a native
   [Anthropic Messages API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-messages-api.html)
   and API-key/short-term-token options; Converse and InvokeModel have different
   wire contracts, so a working AWS SDK example does not establish Messages
   route compatibility.
3. Generate a Bedrock API key or short-term bearer token on the host using
   approved AWS tooling (such as `aws-bedrock-token-generator` for temporary
   tokens) and supply it as `TESTBED_AWS_BEARER_TOKEN_BEDROCK` in the launcher's
   private env file. Never copy the AWS credential directory or refresh tokens
   into a container, run record or source bundle. Pick a run duration within the
   token's validity (Dungeness does not renew it mid-run).
4. Configure the harness with the selected route/model, an explicit local
   budget, its assigned gateway URL and the `testbed` placeholder. A live
   connection test or local run may incur AWS charges: get the user's agreement
   before either. Setup does not launch or submit a run automatically.

Example for Opus 5.5 through the US inference profile:

```yaml
model_access:
  models:
    - provider: amazon-bedrock-claude
      upstream_id: anthropic/claude-opus-5.5
      request_model: us.anthropic.claude-opus-5-5
      api: anthropic-messages
      name_format: request
```

For Astra on Bedrock Responses, replace the model entry with:

```yaml
provider: amazon-bedrock-runtime
upstream_id: openai/gpt-6-astra
request_model: us.openai.gpt-6-astra
api: openai-responses
name_format: request
```

Use a Responses client with `store: false` and explicit conversation history.
This route exposes only Responses inference — not provider-hosted tools,
background execution, stored-response retrieval or `/models` discovery (see
[AWS's Responses API](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-responses-api.html)).

Supported model/profile spellings and comparison rates live in
[`services/gateway/pricing.yaml`](../services/gateway/pricing.yaml). Listed
spellings do not guarantee availability in your AWS account or region, and
comparison credits are not AWS invoice prices. Use a matching Messages or
Responses client, not an AWS client signing InvokeModel/Converse requests.

For failures, distinguish missing runtime support, AWS authentication/permission
errors, model/region availability and gateway errors. Retain the safe error code
and request ID, follow
[gateway recovery](command-harness.md#required-request-error-handling), and never
request credentials or login-file contents in diagnostic reports. Local
execution and OpenRSI remote evidence eligibility are separate; check the
platform's current policy before promising remote submission.

### Native Google protocol

The Google routes expose native `generateContent` and `streamGenerateContent`.
Use a Google client, not an OpenAI client. The gateway validates the native
request, adds credentials and forwards the conversation without converting
messages, function calls, signatures or response events; usage is parsed into
our ledger separately while native response usage fields remain unchanged.

```python
import json, os
from google import genai
from google.genai import types

model = json.load(open(os.environ["DUNGENESS_TASK"]))["models"][0]
assert model["api"] == "google-genai"
client = genai.Client(
    api_key="testbed",
    http_options=types.HttpOptions(base_url=model["base_url"], api_version="v1beta"),
)
response = client.models.generate_content(
    model=model["request_model"],
    contents="Return 42",
    config=types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level="LOW"),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    ),
)
```

The same client setup works for both Gemini API and Vertex: the SDK stays in
API-key mode with the `testbed` placeholder, the harness does not run ADC or
receive project credentials, and the gateway supplies the real key/bearer token
and approved Vertex project path. Execute local tools in the harness and replay
returned native content (including thought signatures) with function results.
Native JSON and fragmented SSE tool rounds are tested with `google-genai==3.6.1`.
See the [SDK configuration](https://googleapis.github.io/python-genai/) and
[Google API reference](https://ai.google.dev/api/generate-content).

#### Installed Google routes

| `provider` | Service | Private launcher inputs |
| --- | --- | --- |
| `google` | Gemini API, `generativelanguage.googleapis.com` | `TESTBED_GEMINI_API_KEY` |
| `google-vertex` | Vertex AI, `aiplatform.googleapis.com`, global location | `TESTBED_VERTEX_ACCESS_TOKEN`, `TESTBED_VERTEX_ACCESS_TOKEN_EXPIRES_AT`, `TESTBED_VERTEX_PROJECT_ID` |

Both routes include `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-argon` and
`gemini-4-hydrogen` with pinned OpenRouter reference rates (requests go directly
to the selected Google API endpoint):

```yaml
model_access:
  models:
    - provider: google-vertex
      upstream_id: google/gemini-4-carbon
      request_model: gemini-4-carbon
      api: google-genai
      name_format: request
```

The compiler supplies `api: google-genai` and harness base URL
`http://gateway:8080/model/google-vertex` (or `.../google`); the SDK appends
`/v1beta/models/{model}:generateContent` or `:streamGenerateContent?alt=sse`.
The routes do not fall back to each other.

For Vertex, sign in on the host with `gcloud auth application-default login`.
The trusted launcher obtains a Cloud-scoped access token and supplies its actual
expiry as an ISO 8601 timestamp. Select the Cloud project explicitly (it needs
billing, the Vertex API enabled and permission to call the model; Dungeness does
not enable APIs or change billing). Refresh tokens stay on the host, and
mid-run renewal is not implemented; use a fresh token and a run duration within
its remaining validity.

The registry's `project_header` reads the project only from the gateway's
trusted authentication recipe and inserts the validated project ID or number
into `/projects/{project}/locations/global/publishers/google` beneath the fixed
Vertex base URL. Neither a harness header nor a supplied URL can choose the
destination; other regions require a separately reviewed route.

Both routes are API-billed (not Google AI Ultra browser or Antigravity
subscription allowances; Google subscription access is not supported). See
[Vertex authentication](https://cloud.google.com/vertex-ai/generative-ai/docs/start/gcp-auth)
and [Gemini API keys](https://ai.google.dev/gemini-api/docs/api-key).

- **Accounting**: native `usageMetadata` supplies input, cached, output and
  thinking counts (`candidatesTokenCount + thoughtsTokenCount`); repeated
  streaming counters are cumulative, not additive. Missing or invalid final
  receipts block further admissions.
- **Policy**: only text, thinking, structured JSON and locally executed function
  calls are supported; hosted tools, remote cached content, file/media inputs
  and unreviewed operations are rejected. Native camelCase and snake_case field
  names are accepted without rewriting (duplicate aliases rejected). When
  `model_access.bounded_requests` is true, the gateway can insert an omitted
  output allowance; explicit allowances are honored or rejected, never silently
  reduced.

Check a native request offline (the model is in the URL, not the JSON body):

```sh
python tools/validate-model-request.py --provider google --model gemini-4-carbon \
  --operation generateContent --request request.json
```

The runtime advertises `google-native-protocol-v1`. Earlier experimental Google
Chat Completions configurations must switch to `api: google-genai` and a native
client; the translation endpoint is removed. OpenAI and Anthropic interfaces are
unchanged. Attested users need a rebuilt, approved runtime before selecting this
protocol.

## Discovering credential inputs

Run from a trusted, pinned Dungeness checkout:

```sh
./dungeness capabilities
./dungeness providers --details
```

`model-credential-inputs-v1` advertises the detailed description and preparation
interface; `providers` without `--details` retains its original JSON exactly.
Detailed output adds `access_routes` with each route's ID, fixed upstream,
operations and `credential_inputs` (names only — no login, credential read or
inference). For OpenAI API access:

```json
{
  "schema_version": 1,
  "environment": {"OPENAI_API_KEY": "TESTBED_OPENAI_API_KEY"},
  "files": {}
}
```

`environment` maps the gateway's private field name to the launcher's input name
(never a directive to pass real values into Docker's environment). ChatGPT's
`files` entry names `DUNGENESS_CODEX_AUTH_FILE`, its gateway variable, mount
destination and required JSON field paths.

## Integrating a trusted launcher

Ordinary `dungeness run` already prepares credentials and tears them down after
containers stop. For a custom trusted launcher, the pinned checkout exposes
`dungeness.credential_access` under `src`:

```python
from dungeness.credential_access import credential_requirements, prepare_credentials

requirements = credential_requirements(["openai", "openai-chatgpt"])
# Obtain these inputs through your trusted local setup, never a harness or prompt.
supplied = {
    "TESTBED_OPENAI_API_KEY": selected_api_key,
    "DUNGENESS_CODEX_AUTH_FILE": selected_private_login_path,
}
with prepare_credentials(requirements, supplied) as (private_paths, empty_env_file):
    # Start your backend with these private file mounts and no real-key env vars.
    # Keep this context open until every container using the files has stopped.
    # private_paths contains host paths, never credential values.
    pass
```

The resolver reads only `supplied` (no ambient credential search, account
switching, refresh or network calls). Missing or malformed inputs fail with
input names, never secret values.

Mount the returned `DUNGENESS_CREDENTIALS_FILE` read-only at
`/run/dungeness/credentials.json` and set the gateway's variable to that
container path. For each described file input, mount its returned host path at
`mount_path` and set `gateway_env` to that container path. Only the gateway
receives these mounts (generated Compose already does this).

The context removes staged files on normal exit, exceptions and cancellation
that unwinds Python; the Dungeness launcher handles SIGTERM and stops containers
before closing it. See
[credential boundaries](model-access.md#credential-non-disclosure-and-container-boundary)
for file permissions, field filtering, teardown caveats and recompile behavior
for older renders.

<a id="where-endpoints-are-maintained"></a>
<a id="adding-an-access-route"></a>
## Maintaining and adding access routes

Endpoints, operations, authentication recipes and usage-parser names live in
[`services/gateway/model-access.json`](../services/gateway/model-access.json).
[`access_config.py`](../services/gateway/access_config.py) validates the data
and [`model_access.py`](../services/gateway/model_access.py) exposes the shared
interface. All routes use the same HTTP handler, including `gateway_route`
aliases. The gateway appends an allowed API operation to `upstream_default` and
rejects conflicting environment overrides; harnesses cannot choose upstream
endpoints.

The optional `error_contract` selects `anthropic`, `openai`, `typesafe` or
`legacy` (the default) independently of route name and `usage_parser`. It opts a
trusted route into a tested rejection format (never inferred from a model name
or request): recognized complete JSON rejections can settle zero usage and allow
caller recovery, while unknown fields, ambiguous errors, incomplete streams and
successful responses without usage are never assumed free. A 429 alone does not
authorize a retry — obey the returned recovery fields. This setting does not
override provider-specific invoice accounting, including OpenRouter charge
lookups.

Routes belong in the trusted registry, not the run specification.
`authentication_method` is the public label (`bearer` or `api-key`); the
`authentication` recipe describes the token source and headers. Another approved
bearer-token endpoint can be added as data with `authentication_method: bearer`
using the existing renderer; a new wire protocol still requires adapter code.

For attested integrations, `python tools/export-access-policy.py` exports the
derived endpoint/method/model policy and registry/pricing digests. Freeze that
policy in the measured runtime, approve it at the verifier and bind endpoint,
method, model and policy digest into run inputs.

### Adding an endpoint or protocol

Add an entry to `access_routes` in `model-access.json` and its model rates to
`pricing.yaml`. Example reusing Chat Completions:

```json
{
  "example-api": {
    "upstream_default": "https://api.example.invalid/v1",
    "upstream_env": "EXAMPLE_API_UPSTREAM_BASE_URL",
    "routes": ["chat/completions"],
    "auth": "gateway_secret",
    "billed": true,
    "passthrough": [],
    "usage_parser": "openai",
    "authentication": {
      "sources": [{
        "headers": {
          "authorization": {"env": "EXAMPLE_API_KEY", "prefix": "Bearer "}
        }
      }]
    },
    "models": {
      "example-model": {"upstream": "example-model", "catalog": "example/example-model"}
    }
  }
}
```

The caller supplies `TESTBED_EXAMPLE_API_KEY`. Discovery, credential
preparation, compiler selection and `/model/example-api/v1/chat/completions`
work without a new Python handler. `models` optionally restricts and maps public
model names (pricing and the run's model allowlist are still required); an
optional `model_header` sends the mapped model in a fixed `x-*` header.

A new wire format or unsupported history fields still require gateway code and
policy tests. Older `providers.json` files remain readable for compatibility;
see [the migration guide](migration.md#route-configuration) instead of
maintaining both formats. Current recipes support one explicit source per route
(multiple accounts, alternative sources and refresh require a separate design).
Keep usage and reference prices complete with no silent paid-API fallback.

Before enabling a new route, validate private staging, missing/expired
credentials, field filtering and cleanup, then streaming, tool history,
accounting, error recovery and an actual harness run. VM packaging and attested
qualification follow separately.
