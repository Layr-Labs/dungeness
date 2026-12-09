# Dungeness CLI reference

This page is the command and run-specification reference for `./dungeness`.
Start with the [operator quick start](quick-start.md) for setup, and see
[architecture](architecture.md) and [DESIGN.md](../DESIGN.md) for the system
map, record model and repository layout.

Personal experiments, knowledge bases and recorded outputs are archived
separately from this repository. Examples below use synthetic record names;
Dungeness ships no benchmark, and operators install trusted tasks, checkpoints,
scaffolds and verifiers from their challenge package. The bundled `command`
agent example only prints its task and makes no model calls. OpenRSI solvers
normally use the `openrsi-space` CLI to build or submit an `openrsi-exec-v1`
harness, which generates the `dungeness-command-v1` descriptor automatically.
For retired native-agent launchers and older run formats, see
[migration notes](migration.md).

## Commit before every run

A run must start from a clean, committed Dungeness worktree. Before launching:

1. Finish and validate the run spec, harness descriptor, trusted task assets,
   model policy and any runtime changes.
2. Commit those inputs to a dedicated branch.
3. Confirm that `git status --porcelain` prints nothing.
4. Launch the committed run spec from that exact checkout.

Do not leave the run spec uncommitted. The run spec does not contain the
Dungeness commit; at launch, Dungeness records the current `HEAD` commit in
`record.json`, together with the branch, dirty state, tracked-diff fingerprint
and untracked-file hashes. Generated run records and run IDs are outputs and do
not belong in the source commit.

If unrelated user changes make the worktree dirty, do not fold them into the
experiment commit. Stop and ask the owner, or prepare the run from a dedicated
clean worktree. A dirty run is explicitly marked `reproducible_from_commit: false`.

Harbor automatically runs the clean verifier after the agent finishes. The
manual `verify` command is only needed to rerun verification later.

## Command Line

Show available commands:

```bash
./dungeness --help
./dungeness <command> --help
```

### `capabilities`

```sh
./dungeness capabilities
```

Print the versioned runtime capability declaration as JSON without initializing
a workspace or contacting a model. Integrators can also read
`runtime-contract.json` directly. See the [compatibility contract](runtime-contract.md).

### `providers`

```sh
./dungeness providers
./dungeness providers --details
```

Print the gateway's implemented access-route IDs as JSON without Docker,
credentials, user configuration or model calls. The command and its `providers`
field retain their historical names (for example, `openai` selects OpenAI API
access with an API key; `openai-chatgpt` selects ChatGPT Codex account access;
see the [route table](model-access.md#llm-access-routes)).

`--details` adds `access_policy` (with its SHA-256 digest) and `access_routes`
(fixed upstream, authentication method, operations and required credential
input names). See the [runtime contract](runtime-contract.md) for schema
semantics and the [integration guide](integrating-model-access.md) for how a
trusted launcher stages credentials and how a harness uses the gateway without
receiving real credentials.

### `init`

Configure the default namespace for newly created user records and create its
namespace directories:

```bash
./dungeness init --namespace users/bx
```

Pass `--force` to replace an existing user namespace configuration. The
configuration normally lives at `~/.config/dungeness/config.toml`; set
`DUNGENESS_CONFIG` to select a different file. Run namespace resolution is:

```text
--namespace
DUNGENESS_NAMESPACE
user configuration
otherwise: error
```

### `setup`

Check `uv`, `uvx`, `docker` and a running Docker daemon, then create `.env`
from `.env.example` when needed:

```bash
./dungeness setup
```

### `run`

Render and execute one run. The preferred input is an authored run
specification, though a task ID under `tasks/` is also accepted:

```bash
./dungeness run sample-starter.yaml
```

CLI options override values in the YAML:

```bash
./dungeness run sample-starter.yaml \
  --max-usd 2 \
  --label purpose=comparison
```

A run spec with `model_access` is required for command execution.

| Option | Meaning |
| --- | --- |
| `--namespace` | Namespace of the new run record |
| `--agent` | Override the selected research agent |
| `--checkpoint REF` | Override the public starting checkpoint commit prefix or `<namespace>/<commit>` |
| `--max-usd USD` | Model-spend cap |
| `--max-model-tokens N` | Explicit model-token ceiling (mutually exclusive with `--no-model-token-limit`) |
| `--no-model-token-limit` | Disable a model-token ceiling inherited from a custom policy |
| `--agent-timeout-sec SECONDS` | Wall-clock limit for the research-agent phase |
| `--env-file PATH` | Harbor environment file relative to the repository root (default: `.env`) |
| `--label KEY=VALUE` | Add searchable metadata; repeatable (CLI labels win on key collision) |
| `--fresh-start` / `--no-fresh-start` | Blank (or keep) the checkpoint candidate before starting |
| `--scaffold-start` / `--no-scaffold-start` | Start from the task's trusted reconstruction scaffold |
| `--resume-from RUN_ID` | Copy a prior run's final candidate files or directories |
| `--run-id` | Supply an explicit unique run ID |
| `--keep-render` / `--no-keep-render` | Retain the rendered Harbor task under the namespaced run directory for inspection |
| `--keep-images` / `--no-keep-images` | Retain run-scoped Docker images after teardown (default: remove them) |

**Optional model-token ceiling:** Standard budget policies have no model-token
ceiling; model usage remains metered with USD, request, concurrency and
execution-time controls unchanged. In a run spec, `budget.max_model_tokens: null`
explicitly disables a policy ceiling, and the gateway reports an unlimited token
allowance as JSON `null` in `/status`.

**Resuming (`--resume-from`):** Replaces each allowed candidate path with the
prior run's saved final artifact, including complete directories. Files outside
those paths come from the trusted checkpoint. Resume accepts regular files and
directories; symlinks and special files in persisted candidates are rejected.
The prior best score is historical context and may describe an earlier
candidate; evaluate the copied candidate to establish its score.

**Scaffold initialization (`initialization.mode: scaffold`):** Distinct from
`blank`. A scaffold task constructs a whitelisted workspace without Git history
or the checkpoint candidate, supplies its declared SDK files as read-only mounts
outside the editable path, and applies the same trusted files to evaluation. The
authoritative checkpoint remains in the run record for provenance but is not
copied into the agent workspace.

### `runs`

Find every canonical run produced from a run spec (by run-spec ID, qualified
reference, or YAML path):

```bash
./dungeness runs sample-starter.yaml
```

The result includes status, reasoning effort, score and run ID. Repeated and
interrupted attempts remain visible. Use `--latest` for the newest attempt or
`--json` for machine-readable output.

### `evals`

Read every canonical evaluation event recorded for a run:

```bash
./dungeness evals <run-id>
```

The target may also be a run directory, its `usage` directory, or an explicit
`usage/events.jsonl` path. The default output is a compact score-and-cost
trajectory, including [challenge-defined metrics](evaluation-events.md).
Use `--jsonl` to emit the complete matching JSON lines unchanged.

### `experiment`

Author `experiment.yaml` under the configured namespace's experiment directory,
for example `experiments/users/bx/runtime-sweep/experiment.yaml`:

```yaml
schema_version: 1
type: experiment
id: runtime-sweep

labels:
  status: planned

relations:
  task: task:projects/dungeness/sample-starter
  claims:
    - claim:users/bx/runtime-effect

design:
  kind: full-factorial
  repetitions: 3

  controls:
    task: task:projects/dungeness/sample-starter
    model_access:
      models:
        - provider: openai
          upstream_id: openai/gpt-6-astra
          request_model: gpt-6-astra
          api: openai-responses
          name_format: request
    budget:
      max_usd: 1
      max_model_tokens: 1000000
    initialization:
      mode: checkpoint
    runtime:
      env_file: .env
      keep_render: false
      keep_images: false
      agent_timeout_sec: 2700

  axes:
    agents:
      - ref: agent:projects/dungeness/command
    checkpoints:
      - ref: checkpoint:public/examples/sample-challenge/62ae3d00d1e01d7bc640b5163cfea8dabffd8392

run_labels:
  purpose: harness-comparison

run_refs: []
artifact_refs: []
```

Keep the research statement and interpretation separate in `claim.yaml`:

```yaml
schema_version: 1
type: claim
namespace: users/bx
id: reasoning-effort-effect

relations:
  experiment: experiment:users/bx/runtime-sweep

statement: >-
  Requested reasoning effort affects verified improvement at equal budget.

predictions:
  - Higher effort improves median verified outcome.
  - Improvement has diminishing returns between high and xhigh.

estimands:
  primary:
    name: verified_relative_improvement
    formula: (reference_score - final_verified_score) / reference_score

analysis_plan:
  comparisons:
    - Compare effort levels within the fixed checkpoint.

limitations:
  - Three repetitions provide only an exploratory variance estimate.
```

Multiple claims may reference the same experiment, including competing analyses
from other users or agents. Claim catalog tooling is not implemented yet, so
claim identity is authored explicitly. The experiment stays the executable core
(controls, axes, repetitions, run-spec references) while the claim carries the
hypothesis and interpretation rules.

Materialize one independently runnable run spec per matrix cell (accepts an
experiment ID in the default namespace, YAML path, or directory):

```bash
./dungeness experiment create runtime-sweep
```

`create` validates the template, writes qualified `relations.run_specs` back
into it, and creates the files under `run-specs/<namespace>/<experiment-id>/`.
The namespace is inferred from the configured default and recorded explicitly.
Creation does not launch agents or spend model budget.

Validate and review an experiment before running:

```bash
./dungeness experiment run runtime-sweep --dry-run
./dungeness experiment run runtime-sweep
```

`experiment run` displays the run count and nominal USD budget before asking for
confirmation, then executes all referenced cells sequentially through the
ordinary `run` path (each cell can also be run individually with `dungeness run`).
The experiment artifact is not automatically rewritten with results yet.

| Option | Meaning |
| --- | --- |
| `--namespace` | Namespace override for all resulting run records |
| `--env-file PATH` | Environment-file override for all experiment cells |
| `--label KEY=VALUE` | Additional run label applied to every cell; repeatable |
| `--dry-run` | Validate and list cells without executing them |
| `--yes` | Skip the budget confirmation prompt |
| `--continue-on-error` | Attempt later cells after a run fails |

### `verify`

Every normal run is verified automatically. To rerun the exact clean verifier
later, first create the run with `--keep-render`, then execute:

```bash
./dungeness verify <run-id> [candidate] [--memory LIMIT]
```

An explicit candidate file or directory may be supplied as the second positional
argument (defaults to the run artifact). `--memory` overrides the Docker memory
limit recorded in the retained run.

### `clean`

Release Docker containers, networks and run-scoped images left behind by
finished runs:

```bash
./dungeness clean [--yes] [--force]
```

A run creates internal and outbound Docker networks, with an additional private
network when an assigned problem service or evaluation sidecar is present, plus
run-scoped images.
`run` removes these by default, including after an interrupt. Use `--keep-images`
or `runtime.keep_images: true` only for debugging. Orphaned networks can exhaust
Docker's address pools; the preflight estimates capacity for default pools, while
custom pool configuration and actual topology determine available room.

`clean` refuses to touch anything while a run appears to be executing, since a
live environment is indistinguishable from a leaked one; pass `--force` only
when you know the run is dead, and `--yes` to skip confirmation. To raise the
ceiling permanently, set `default-address-pools` in `~/.docker/daemon.json`
(this restarts the daemon, which kills any run in flight).

### `prune`

Permanently remove a local run:

```bash
./dungeness prune <run-id> [--yes]
```

Prune asks for confirmation (unless `--yes` is passed) and refuses to remove a
run referenced by another canonical run record.

## Run Specifications

A run spec is a namespaced, reviewable configuration for one execution. Optional
fields include `budget.max_model_tokens`, `initialization.resume_from` and
additional labels. Select access routes in `model_access.models[].provider`
alongside each model; see [model-access terms](model-access.md),
[selecting models](integrating-model-access.md#selecting-models) and
[command harnesses](command-harness.md).

External web access is disabled:

```yaml
web_search:
  mode: disabled
```

Search and fetch budgets are always zero. Legacy `optional`, `disabled-v1` and
`optional-v1` settings remain parseable but do not enable web traffic; assigned
problem resources remain available. The [gateway request policy](gateway-request-policy.md)
also rejects provider-hosted search; local tools may search bundled files.

Strategy profiles, run-spec `evaluation`, `research_state` and
`initialization.knowledge_base` are rejected with migration messages. Bundle
research instructions, documents, retrieval code and subagents into the harness.
The task still selects the trusted evaluator and its resource limits; runtime
instructions describe candidate paths, tools, accounting and the deadline, not
evaluation frequency or researcher topology.

When a run spec omits `namespace`, its identity namespace is inferred from the
configured default. The resulting run namespace is resolved independently
through `--namespace`, `DUNGENESS_NAMESPACE` or user configuration. Both
resolved namespaces are recorded in `record.json`. Root-level YAML files under
`run-specs/` are ignored by Git; place a spec in a descriptive subdirectory to
commit or share it.

Task, agent and checkpoint references are fully qualified because each record
may belong to a different namespace. The exact run-spec YAML, including its path
and SHA-256 hash, is embedded in `record.json`.

Generated run IDs begin with the run-spec ID:

```text
<run-spec-id>-<UTC timestamp>-<unique suffix>
```

Experiment-generated run-spec IDs already include the experiment and matrix cell
identity (for example `sample-harness-sweep-command-c6f6d2c-r1-20260821T190000Z-a1b2c3d4`),
so run directories map back to their spec and experiment without opening the
record. Explicit `run_id` and `--run-id` values override this convention.

An agent manifest declares a Docker image and `dungeness-command-v1` entrypoint.
It cannot select a host adapter, native authentication or host launcher
configuration. Prices, credentials and upstream endpoints remain trusted gateway
configuration; accounting uses `services/gateway/pricing.yaml`, and unpriced
combinations are rejected before reaching the provider.

## Name Resolution

Record types, namespace conventions, record relations and the repository layout
are defined in [DESIGN.md](../DESIGN.md). CLI-specific resolution rules:

- Physical paths conventionally mirror namespaces, and the CLI infers the
  configured default namespace when resolving unqualified names (for example,
  `experiment run runtime-sweep` looks under `experiments/users/bx/` when the
  default is `users/bx`). Manifest fields remain authoritative (for example,
  files under `checkpoints/sample-challenge/` retain their logical namespace
  `public/examples/sample-challenge`).
- Editable tasks and agents follow `tasks/<namespace>/<task>/task.yaml` and
  `agents/<namespace>/<agent>/agent.yaml`. Unqualified task and agent names
  first resolve in the configured namespace, then fall back to a unique shared
  definition: a user-created `agents/users/bx/command/` overrides the project
  definition for `--agent command`; pass `agent:projects/dungeness/command` to
  select the shared definition explicitly.

## Run Records and Event Stream

Each new execution writes `runs/<namespace>/<run-id>/record.json` before
Harbor starts and finalizes it with status, usage, scores and execution summary.
Commands accept a run ID without requiring its namespace path.

The universal envelope is:

```json
{
  "schema_version": 1,
  "id": "<run-id>",
  "type": "run",
  "namespace": "users/bx",
  "created_at": "2026-08-20T20:00:00.000Z",
  "published_at": "2026-08-20T21:00:00.000Z",
  "labels": {"purpose": "baseline"},
  "relations": {
    "task": "task:projects/dungeness/sample-starter",
    "problem": "problem:public/sample-challenge/sample-problem",
    "checkpoint": "checkpoint:public/examples/sample-challenge/<commit>",
    "agent": "agent:projects/dungeness/command",
    "run_spec": "run-spec:users/bx/sample-starter-1usd"
  },
  "data": {}
}
```

`data.configuration` preserves the complete non-secret configuration:

- authored source manifests with paths and SHA-256 hashes;
- resolved policies, resources, verifier settings, initialization and limits;
- parsed Harbor task, job and Compose documents;
- the exact rendered instruction; and
- Harbor, LiteLLM and Python launcher versions.

Environment-file contents and real provider credentials are never copied into
the record.

`usage/events.jsonl` is the canonical chronological run event stream. Each line
has a schema version, source, event kind, run-local sequence number,
`observed_at`, `recorded_at` and event-specific `data`. It interleaves:

- model requests, including the effective prompt and tool definitions;
- provider-visible reasoning summaries or `reasoning_content`;
- complete model response events, tool calls and usage;
- evaluator scores (`evaluation.completed`, with the cumulative normalized USD at that point) and malformed-input refunds (`evaluation.refunded`); and
- historical web, knowledge-base and research-state records, when reading older runs.

In compiled runs, only the gateway mounts `usage/`: it mediates requests to the
stateless `dev-scorer` on `problem_internal`, retains hash-verified passing
candidates under `usage/passing-candidates/`, and writes evaluation events
directly (its `/internal/events` collector remains gated by `usage/.event-token`,
which is never mounted into `main`, `problem` or `dev-scorer`). `summary.json`
is an atomically refreshed derived cache of current usage and evaluation state.

The event log never records authorization headers or provider credentials. It
can contain source code, tool output, prompts and retrieved documents, so treat
it as a potentially sensitive run artifact. OpenAI does not expose raw hidden
chain-of-thought, so OpenAI routes record requested reasoning summaries and
token counts; other protocols may expose `reasoning_content`, and the gateway
retains accepted provider-visible history rather than inventing hidden reasoning.

For the execution boundary and per-run container topology, see
[architecture](architecture.md#per-run-topology) and
[services/DESIGN.md](../services/DESIGN.md).

## Caveats

- `dungeness verify` reuses the verifier memory limit recorded in the retained
  run; `--memory` overrides it.
- Harbor's clean `no-network` verifier is supported on Linux. On macOS, the
  agent and evaluation-sidecar records are still produced, but official clean
  verification should run on Linux.
- A global artifact catalog and agent-visible artifact search are not yet
  implemented; current outputs remain under their run directories.
- Subscription budgeting is normalized token accounting, not actual provider
  billing, and may exceed the configured cap by the final in-flight response.
