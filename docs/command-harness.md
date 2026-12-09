# Command harnesses

`dungeness-command-v1` runs arbitrary installed software inside Harbor's
container through a trusted adapter (`adapters/harbor/command_agent.py` and
`command_runner.py`). It is the only supported execution path: the harness does
not choose a host Python import and cannot select a built-in agent. Research
strategy, memory, and completion decisions belong to the harness.

The former `research_state` controller, run-spec evaluation profiles, and
web-research strategy profiles are removed; specs that request them fail
explicitly. Historical experiments require their original revision. External web
search and fetch are disabled; assigned problem resources remain available
through the internal problem service (see [runtime architecture](architecture.md)).

Harness authors and coding agents must implement
[request-error handling](#required-request-error-handling) in their model
adapter or CLI wrapper; a gateway error is not automatically feedback to the
research model.

## Packaging and container boundary

An agent descriptor has the ordinary identity fields, `execution_mode: installed`,
a Dockerfile, and:

```yaml
execution:
  interface: dungeness-command-v1
  entrypoint: ["python3", "/opt/harness/agent.py"]
```

- The Dockerfile must include Python 3 for the runner. Install all dependencies
  at build time; the container has no direct internet route and runs on
  [isolated internal bridges](network-isolation.md) with no host bridge address.
- Raw sockets, network administration (`NET_RAW`, `NET_ADMIN`), and
  setuid/file-capability escalation are unavailable; ordinary sockets,
  subprocesses, and workspace writes remain supported.
- Bundle papers, local databases, indexes, and retrieval software in the harness
  image in any layout your agent supports. Dungeness does not create a knowledge
  service, inject retrieval instructions, or intercept file reads; remove the
  old `initialization.knowledge_base` option. Child processes can provide local
  services.

## Model access and pricing

The run spec selects model access independently of the harness:

```yaml
model_access:
  models:
    - provider: openai
      upstream_id: openai/gpt-6-astra
      request_model: gpt-6-astra
      api: openai-responses
      name_format: request
  max_parallel_requests: 4
```

- All models require entries in the trusted pricing schedule
  (`services/gateway/pricing.yaml`), which is runtime data rather than a
  source-code whitelist. An enclosing service such as OpenRSI can install a
  frozen, authenticated catalog snapshot before compiling a run; the compiler,
  gateway, and verifier share that snapshot, and submitted agents cannot set
  their own rates.
- The trusted launcher supplies private credential inputs reported by
  `dungeness providers --details` (not derived from vendor names). ChatGPT uses
  `DUNGENESS_CODEX_AUTH_FILE` pointing to private JSON with
  `tokens.access_token` and `tokens.account_id`; newly compiled runs stage only
  the required fields and remove the snapshot on teardown while leaving the
  caller's login unchanged. The harness receives placeholder access only. See
  [integrating model access](integrating-model-access.md).
- Kimi Code and direct Moonshot routes are retired. Harnesses own any protocol
  conversion and can use SDKs directly without a Codex dependency; the gateway
  forwards supported native requests and meters usage.
- Request validation, OpenRouter account defaults, output limits, and shared
  spending/concurrency rules are enforced by the
  [gateway request policy](gateway-request-policy.md) (including
  [shared model admission](gateway-request-policy.md#shared-model-spending-and-simultaneous-requests)).

## Runtime environment, evaluation, and lifecycle

- **Task file and env:** The runner sets `DUNGENESS_TASK` (path to the JSON
  task file containing `schema_version`, `instruction`, `workspace`, `models`
  with gateway `base_url`, `model`, `execution`, `resume`, `output_log`, and
  `remaining_seconds`), `DUNGENESS_WORKSPACE`, `DUNGENESS_AGENT_DEADLINE_EPOCH`,
  and `DUNGENESS_AGENT_TIMEOUT_SEC`, alongside container variables
  `TESTBED_GATEWAY_URL` (`http://gateway:8080`) and optional `CANDIDATE_PATH`,
  `DEV_SCORER_URL` (`http://gateway:8080/evaluator`), and
  `DUNGENESS_PROBLEM_URL` (`http://gateway:8080/task`). Subagents may be
  ordinary processes or threads in the container; all model traffic shares the
  run's gateway allowlist, budget, and concurrency envelope.
- **Evaluation:** `evaluate [--json] [PATH]` (defaulting to `CANDIDATE_PATH`)
  uploads candidate bytes (`application/octet-stream` for a file or
  `application/x-tar` for a directory, up to
  `DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES`, default 16 MiB, ceiling 32 MiB) to
  `POST $DEV_SCORER_URL/score` (`http://gateway:8080/evaluator/score`) and
  prints the structured response; workers need not overwrite one shared path.
  `run-status` queries `/status` and `/evaluator/status` (`submissions_used`,
  `submissions_limit`, `submissions_remaining`, `best_score`, and
  `max_parallel_evaluations`). The gateway enforces the submission cap
  (`DUNGENESS_MAX_SUBMISSIONS`, default 200; sidecar HTTP 400 archive rejections
  are refunded) and parallel evaluation limit (`budget.evaluation.max_parallel`
  / `DUNGENESS_MAX_PARALLEL_EVALUATIONS` in `1..16`, default 1, with a bounded
  FIFO wait queue of `DUNGENESS_EVALUATOR_MAX_WAITERS`, default 16, ceiling 32),
  forwards opaque bytes to the stateless `dev-scorer` on `problem_internal`,
  retains hash-verified passing snapshots under `usage/passing-candidates/`, and
  records ordered evaluation events. Gateway and verifier records are the
  authoritative evidence, not harness logs.
- **Logs and signals:** The runner merges stdout and stderr into
  `/logs/agent/harness-output-<attempt>.txt` (capped at 64 MiB with a companion
  `.coverage.json`), forwards `SIGTERM`/`SIGINT` to the process group
  (escalating to `SIGKILL` after 5 seconds), and terminates remaining
  process-group children on exit. Container teardown handles detached processes.
- **Continuation:** Exit code `75` selects an optional
  `execution.resume_entrypoint` when the run has remaining
  `runtime.continuation.max_resumes` and remaining time (at least
  `runtime.continuation.min_remaining_sec`, default 600 seconds in compiled run
  specs; 60-second fallback in `CommandAgent`). Normal nonzero exits fail. No
  automatic host-failure recovery is implied.

## Required request-error handling

Every harness adapter or CLI wrapper must implement the gateway recovery
contract in [error handling and recovery](error-handling.md). Inspect the
structured `run_action` (`stop` or `continue`), `retryable`, `code`, and
`action` fields under `diagnostic` or `error` rather than relying on HTTP
status or subprocess exit code alone, and test failure recovery offline on the
actual wrapper.

## Migrating bundled agents

The bundled Codex, Claude Code, Pi, and Prime Agent presets, native launchers,
CLI login helper, and OAuth refresh proxy are removed. Package your preferred
agent in the submitted Docker image and launch it from `execution.entrypoint`.
Set CLI options, reasoning settings, and protocol compatibility inside the
harness; run-level native `agent_options` are rejected. To resume, implement
`execution.resume_entrypoint` and retain session state inside the container.

OpenRSI's current submission interface is `openrsi-exec-v1`; its adapter also
accepts historical harness manifests. Its public CLI accepts a Dockerfile and
entrypoint and installs the trusted command adapter. The
`agents/projects/dungeness/command` example is only a no-model smoke command.
Historical bundled-agent experiments require their original runtime revision.
