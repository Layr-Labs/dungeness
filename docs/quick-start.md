# Local operator guide

This guide is for a standalone operator using a source checkout. OpenRSI users
should follow their platform's setup and submission instructions: the platform
installs trusted problem inputs, selects its runtime pin and controls publication.
Local Dungeness runs do not create official scores or attestation receipts.

For the system overview and trust boundary, see [architecture](architecture.md).
`dungeness-command-v1` is the only execution interface: solvers may package any
coding agent (including Codex or Claude Code) inside their image, and research
strategy, memory, knowledge retrieval, evaluation cadence and completion decisions
belong to the harness. See [command harnesses](command-harness.md).

## Quick start for operators

Prerequisites: Git, uv, uvx, Docker and access to the pinned task source. Linux
is required for Harbor's clean no-network verification. macOS supports development
and agent/sidecar runs, but does not establish equivalent final verification.
The assigned task declares its agent and verifier resource requirements.

### 1. Configure your workspace and model access

```sh
./dungeness setup
./dungeness init --namespace users/alice
```

Choose your own namespace. `setup` checks required tools and creates `.env`
from `.env.example` if needed; it does not install Docker or log in to a provider.
Inspect the routes and required inputs supported by this checkout:

```sh
./dungeness capabilities
./dungeness providers --details
```

Configure only the selected route's inputs in the private `.env`, for example
`TESTBED_OPENAI_API_KEY`. ChatGPT uses `DUNGENESS_CODEX_AUTH_FILE`, pointing to a
private login document; Claude account access uses a token and its actual expiry.
The caller obtains and refreshes those credentials before the run. The launcher
stages only required fields for the gateway and removes its copies after teardown.
See [authentication](model-access.md) and [account access](model-access.md#account-and-subscription-access).
Never commit credentials or put them in the harness image.

**Model calls consume your API credits or subscription allowance.** A normalized
USD cap is an experimental comparison budget, not a guaranteed cash-billing
limit. Actual usage is retained, including any final-response overshoot.
Credentials stay outside committed inputs; command harnesses receive gateway
access rather than your upstream credentials.

### 2. Prepare a committed run

Install a trusted challenge package containing its task, problem, checkpoint and
verifier into the corresponding record directories. Dungeness ships the runtime
and a command-agent example; challenge definitions belong to the challenge owner.
OpenRSI's public CLI prepares these inputs for its local and remote runs.

Write a run spec under `run-specs/users/alice/` selecting the installed task,
agent, checkpoint, model access and limits. See the
[CLI and run-spec reference](cli-reference.md). Install agent dependencies into its
image before execution; the research container cannot download them.

Commit the trusted inputs and run spec on your experiment branch:

```sh
git switch -c research/alice-run
git add tasks/ problems/ checkpoints/ verifiers/ scaffolds/ agents/ run-specs/
git commit -m "Configure trusted task and run inputs"
git status --short
```

Run from a clean checkout so provenance includes an exact source revision.
Keep unrelated changes separate from experiment inputs.

### 3. Run and inspect

The following command starts model usage under the limits you selected:

```sh
./dungeness run run-specs/users/alice/run.yaml
./dungeness runs run-specs/users/alice/run.yaml
./dungeness evals RUN_ID
```

Harbor runs the clean verifier after the agent finishes. Inside the container,
`evaluate --json PATH` checks an intermediate candidate; the evaluator and gateway
record its score and cumulative usage independently of the harness's logs.

Outputs are created locally under `runs/<namespace>/<run-id>/`. They are ignored
by Git and excluded from runtime distributions. Keep them in local or service
artifact storage; commit run **inputs**, not traces. `verify`, continuation,
the optional transcript tools and cleanup commands still work on retained local
outputs. See [runtime distribution](runtime-distribution.md) for source bundles,
[migration notes](migration.md) for upgrades, and [development](development.md)
for offline regression checks (`make check`).

## Compatible provider profiles

The gateway records HTTP 400 JSON `invalid_request_error` responses as zero-token
receipts and releases their simultaneous request slots. Rejected requests still
count toward the request limit. HTTP 422 responses, ambiguous errors, and
successful responses without usage remain accounting failures and block
subsequent model calls. No provider-name exception infers free usage from a
plain-text error.

[`services/gateway/model-access.json`](../services/gateway/model-access.json)
defines all routes, and `services/gateway/pricing.yaml` provides reference
pricing. Operators can add reviewed entries for compatible upstreams before
compiling a run and building its gateway image; an enclosing platform may install
its own pinned schedule, and the exact schedule and registry used for a run must
be retained. Profiles and pricing are trusted operator inputs, never accepted
from the harness or its run request.
