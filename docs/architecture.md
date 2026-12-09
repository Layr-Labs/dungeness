# Runtime architecture

This page is a map of the current runtime. It explains how the components of a
run fit together and links to the document that owns each detail. Route tables,
request limits, record schemas and recovery codes live in those documents, not
here.

## Purpose and trust boundary

Dungeness runs one supplied harness against one supplied problem. The harness
owns its agent loop, prompts, memory, tools and candidate selection. The runtime
owns container isolation, model mediation, usage accounting and evaluation
evidence. A caller, either an operator using `./dungeness` or an enclosing
platform, selects the problem, harness, models, prices, credentials and limits.

```mermaid
flowchart LR
    Caller["Caller: operator or enclosing platform"]
    subgraph Runtime["Dungeness runtime (trusted)"]
        Compiler["Compiler and execution adapter"]
        Gateway["Gateway and usage ledger"]
        Verifier["Stateless evaluation sidecar and clean verifier"]
    end
    Harness["Harness container (untrusted, dungeness-command-v1)"]

    Caller -->|"run spec, task, pricing, credentials"| Compiler
    Compiler -->|"task file named by DUNGENESS_TASK, /workspace/repo"| Harness
    Harness <-->|"model requests, assigned resources, evaluate"| Gateway
    Gateway -->|"opaque candidate bytes"| Verifier
    Runtime -->|"record.json, usage/, harbor/"| Caller
```

The runtime trusts the host and the Docker administrator. It records execution
evidence; acceptance, attestation, publication and leaderboard policy belong to
the caller. See [records and execution](../DESIGN.md#trust-boundary).

The runtime deliberately does not provide:

- host-side agent presets or launchers; `dungeness-command-v1` is the only
  execution interface ([command harnesses](command-harness.md));
- a knowledge-base service, artifact catalog or research-strategy controller;
- external web search or fetch; the compatibility endpoints return HTTP 410.

## Components

| Component | Code | Responsibility | Reference |
| --- | --- | --- | --- |
| Compiler and records | `dungeness`, `src/dungeness/compiler.py`, `src/dungeness/records.py` | Resolve records, render the Harbor task and Compose topology, write `record.json`. | [Records and execution](../DESIGN.md), [CLI](cli-reference.md) |
| Sandbox and execution | `src/dungeness/execution/`, `adapters/harbor/`, `agents/common/` | Start one isolated run, launch the harness entrypoint, handle continuation and cleanup. | [Command harnesses](command-harness.md), [network isolation](network-isolation.md) |
| Gateway | `services/gateway/`, `model-access.json` | Validate native requests, authenticate upstream, filter credential echoes, serve assigned resources, and mediate evaluation. | [Gateway design](../services/DESIGN.md), [request policy](gateway-request-policy.md), [model access and authentication](model-access.md), [assigned resources](problem-service.md) |
| Usage ledger | `services/gateway/gateway_usage.py`, `pricing.yaml` | Price usage, enforce spending and request limits, append the canonical event stream. | [Request policy](gateway-request-policy.md#shared-model-spending-and-simultaneous-requests), [evaluation events](evaluation-events.md) |
| Evaluation | Challenge-owned bundles installed under `verifiers/` | Score intermediate candidates and verify the final candidate. | [Records and execution](../DESIGN.md#trust-boundary), [evaluation events](evaluation-events.md) |

## Per-run topology

Harbor runs each trial as its own Docker Compose project with no published host
ports and no shared network names.

```mermaid
flowchart LR
    subgraph Agent["agent_internal (isolated bridge)"]
        Main["main: harness"]
    end
    subgraph Problem["problem_internal (isolated bridge, optional)"]
        Prob["problem: task service"]
        Scorer["dev-scorer: stateless grader"]
    end
    GW["gateway"]
    Final["clean verifier (no network)"]
    Up["fixed provider origins"]

    Main -->|"/model/..., /task, /evaluator/*, /status"| GW
    GW -->|"/task, /task/files/name"| Prob
    GW -->|"/score (opaque bytes)"| Scorer
    GW -->|"external_egress"| Up
```

- `main` holds the workspace prepared from the selected checkpoint or
  scaffold. It reads its instruction, workspace and assigned models from
  the JSON file named by `DUNGENESS_TASK`.
- `gateway` is the only service with provider credentials and an egress
  network. It joins both internal bridges to serve requests, not to route
  packets.
- `problem` runs a challenge-supplied, read-only task service reachable only
  by the gateway. See [assigned resources](problem-service.md).
- `dev-scorer` is a stateless, challenge-supplied sidecar on `problem_internal`
  (`stateless-evaluator-v1`) with no `usage/` mount, event token, or egress.
  The gateway mediates `/evaluator/status` and `/evaluator/score`, forwards
  opaque candidate bytes without unpacking archives, enforces submission and
  concurrency caps, persists validated passing candidates under
  `usage/passing-candidates/`, and records ordered `evaluation.completed`
  events.
- After the harness exits, Harbor runs the clean verifier in a separate
  `network_mode: none` container on the approved candidate paths.

The isolation controls are:

1. Both internal bridges use Docker's `isolated` gateway mode for IPv4 and IPv6,
   so containers cannot reach host listeners through a bridge address.
2. The gateway drops all capabilities, runs with a read-only root and
   `no-new-privileges`, and disables IPv4 and IPv6 forwarding. The harness drops
   `NET_RAW` and `NET_ADMIN` and also runs with `no-new-privileges`.
3. Credential files and the usage directory are never mounted into `main`,
   `problem`, or `dev-scorer`.
4. The launcher strips ambient provider variables before starting Harbor; the
   gateway ignores ambient proxy settings and honors only an explicit
   `DUNGENESS_MODEL_HTTPS_PROXY`.

`make check-run-isolation` tests these controls with two simultaneous runs. See
[network isolation](network-isolation.md) for requirements and scope, and
[credential boundaries](model-access.md#credential-non-disclosure-and-container-boundary)
for mounts and permissions.

## Model request lifecycle

The harness calls its assigned gateway URL with a placeholder credential, in the
model's native protocol. The gateway does not translate between protocols.

```mermaid
sequenceDiagram
    participant H as Harness
    participant G as Gateway
    participant L as Usage ledger
    participant U as Provider

    H->>G: Native request to assigned base_url
    G->>G: Validate transport, headers and native schema
    G->>G: Load credentials, check model allowlist and price
    alt Rejected
        G-->>H: Structured error, nothing sent upstream
    else Admitted
        G->>L: Wait for a request slot, record request in flight
        G->>U: Request with gateway-held credentials
        U-->>G: Response or stream
        G-->>H: Output with credential echoes redacted
        G->>L: Settle usage and release the slot
        G-->>H: Completion event after settlement
    end
```

- Validation precedes admission. Unsupported fields, hosted tools, opaque
  server-side state and undeclared models are rejected before a request slot is
  taken or any upstream traffic occurs.
- Admission uses actual accounted spending. In-flight calls are not reserved in
  dollars, so they can overshoot the budget once the cutoff is reached.
- The ledger records each admitted request in `usage/summary.json` before the
  upstream call. If usage cannot be settled, or a restarted gateway finds an
  unsettled request, further model admissions are blocked rather than treated
  as free.
- Completion events are held until the ledger has settled, so the harness never
  observes stale spending after its final token.
- Every request is priced against the run's pinned schedule as
  `normalized_usd`, a comparison cost. API routes also record `billed_usd`:
  for OpenRouter it is the provider-reported charge, and both values constrain
  admission; for other API routes it equals the reference estimate.
  Subscription routes and text-only price entries record no `billed_usd`.

Exact schemas, limits, deadlines and the harness recovery table are in the
[request policy](gateway-request-policy.md) and
[command harnesses](command-harness.md#required-request-error-handling).

## Evidence

Each run writes `runs/<namespace>/<run-id>/`. `record.json` holds the resolved,
non-secret configuration and final status. `usage/events.jsonl` is the
append-only event stream for model exchanges and evaluator results;
`usage/summary.json` is a derived cache, and `usage/passing-candidates/` stores
hash-verified passing candidate snapshots retained by the gateway. `harbor/`
holds execution output. See
[persistent run storage](../DESIGN.md#persistent-run-storage) and
[evaluation events](evaluation-events.md).

## Implemented invariants

1. Internal bridges are isolated for IPv4 and IPv6, and the gateway does not
   forward packets between its networks.
2. Credentials and the usage directory are never mounted into `main`,
   `problem`, or `dev-scorer`.
3. Transport, header and native-schema validation happen before a request slot
   is acquired or upstream traffic is sent.
4. Each admitted request is recorded in `usage/summary.json` before dispatch;
   unresolved usage, or an unsettled request found after a restart, blocks
   further model admissions.
5. Responses pass through literal credential-echo filtering, and completion
   events are held until usage is settled.
6. Final verification runs in a separate `network_mode: none` container that
   receives only the candidate's `allowed_paths` and the trusted files pinned
   by the verifier's `evaluator.lock.yaml`.

## Integration surface

Callers check a pinned runtime without credentials or Docker:

- `./dungeness capabilities` prints `runtime-contract.json`
  ([runtime contract](runtime-contract.md));
- `./dungeness providers --details` lists access routes and credential inputs
  ([model-access terms](model-access.md));
- `dungeness.credential_access` stages selected credentials for a custom
  launcher ([integration guide](integrating-model-access.md#integrating-a-trusted-launcher)).

Source bundles and pinning are described in
[runtime distribution](runtime-distribution.md); upgrades in
[migration](migration.md).
