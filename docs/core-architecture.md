# Dungeness Core Architecture Specification

> [!NOTE]
> The key words **MUST**, **MUST NOT**, **SHOULD**, and **MAY** in this specification are to be interpreted as described in RFC 2119. Sections distinguish **Implemented Runtime** behavior in this repository from **Enclosing Platform** responsibilities and **Target Extensions**.

---

## 1. Thesis, Trust Boundary & Platform Taxonomy

### 1.1 Core Definition & Harness Dimensions

**Dungeness** is a containerized execution, model-mediation, cost-accounting, and candidate-grading kernel for **untrusted agent harnesses**. By holding the task definition, wall-clock window, spend ceiling, reference pricing schedule, and permitted model pool fixed across runs, Dungeness isolates **harness architecture** as the experimental variable across four fundamental systems dimensions:

1. **Parallel Topologies & Search** — multi-agent coordination, tree or evolutionary search, and evaluator-guided fan-out operating under a shared wall-clock deadline and spend cap;
2. **Episodic Handoff & State Distillation** — serializing bounded state across hard context or process resets without carrying unbounded raw transcripts across episodes;
3. **Dynamic Model & Effort Routing** — allocating sub-problems or individual inference calls across heterogeneous specialist models and reasoning-effort tiers under explicit cost/latency trade-offs; and
4. **Long-Horizon Memory & Context Control** — compaction, pruning, structured state management, and invariant retention as sequential task history grows beyond effective context windows.

```mermaid
flowchart LR
    subgraph Platform["1. Enclosing Platform (Optional Manager / Hosted Verifier)"]
        P["Identity, Quotas, Problem Packaging, Host Isolation, Credential Vault & Timing Receipts"]
    end

    subgraph Kernel["2. Dungeness Core Kernel (Trusted Computing Base)"]
        K1["Plane 1: Isolated Bridges & Container Sandbox"]
        K2["Plane 2: Native-Protocol Policy Gateway"]
        K3["Plane 3: Crash-Durable Dual Ledger & Graders"]
    end

    subgraph Harness["3. Untrusted Solver Harness (dungeness-command-v1)"]
        H["Arbitrary Agent Binaries, Swarms, Memory, Routers & Local Compilers"]
    end

    P -->|"Pinned runtime + pricing.yaml + run-spec + credentials"| Kernel
    Kernel <-->|"DUNGENESS_TASK + /workspace/repo + HTTP :8080 + evaluate"| Harness
    Kernel -->|"record.json + usage/events.jsonl + passing-candidates/"| Platform
```

**Explicit Non-Goals (Excluded from the Trusted Computing Base):**
- Host-side agent presets or vendor CLI launchers (`dungeness-command-v1` is the sole supported harness interface; solver dependencies live inside the harness container image).
- Built-in knowledge-base services, SQLite artifact catalogs, or runtime research-strategy schedulers.
- Outbound general web search or arbitrary URL fetch (`web_search` resolves strictly to `disabled`; historical web endpoints return `HTTP 410`).

### 1.2 Platform Classes (`C1`–`C9`) & Problem-Routing Rule

Agent and model evaluation systems occupy nine distinct architectural classes determined by **what artifact is untrusted**, **where inference executes**, and **what budget is attested**:

| Class | Archetype | Representative Systems | Submitted Artifact & Trust | Model Access & Metering | Architectural Boundary vs. Dungeness |
| --- | --- | --- | --- | --- | --- |
| **C1** | **Model Safety & Capability Evals** | Inspect AI, Hawk, HAL | Trusted researcher scaffold runs against target models | Standing model proxy; cost/accuracy Pareto logging | Benchmarks *models* under fixed scaffolds rather than untrusted competing harnesses. |
| **C2** | **Task-Author Model Benchmarks** | Hosted task-authoring proxies | User submits *evaluation tasks* swept across hosted models | Platform-hosted model proxy | Inverted submission direction: users author tasks, not solver harnesses. |
| **C3** | **Single-Trial Rollout Engines** | Stock Harbor (`0.18.0`) | Host adapter or in-container CLI | Raw environment keys or generic translation proxies | Reused by Dungeness strictly as a low-level Docker Compose trial runner; lacks a native-protocol firewall, secret isolation, or dual ledger. |
| **C4** | **RL Post-Training Fleets** | Verifier-driven RL training stacks | Environment + reward rubric coupled to inference/training clusters | Dedicated multi-node GPU inference engines | Updates *model weights* via policy gradients rather than evaluating submitted black-box harnesses. |
| **C5** | **Offline Code Competitions** | Air-gapped notebook/container competitions | **Untrusted** offline container or notebook | **No network**; single-node local GPU weights only | Prohibits frontier API inference and mid-run metered evaluator feedback; reduces to local quantization fit. |
| **C6** | **Domain Cyber Competitions** | Autonomous cyber reasoning competitions | **Untrusted** multi-container reasoning systems | Budgeted translation proxy | Hard-wired to domain-specific vulnerability workflows rather than a minimal general harness kernel. |
| **C7** | **Static Candidate Submission** | Static artifact benchmark CLIs (e.g., Yukon) | **Untrusted static candidate files**; agent runs on solver hardware | `0 USD` server inference cost; local solver compute and subscriptions | Optimal when *only the final artifact* matters (fast deterministic grading, zero server LLM spend), but **cannot** attest spend, clock, or generalization on unseen tasks. |
| **C8** | **Interactive App Sandboxes** | Managed developer sandboxes & workflow hosts | Interactive user sessions and app containers | User-supplied keys or un-metered interactive logins; open egress | Optimized for interactive developer ergonomics rather than zero-egress adversarial isolation or comparable cost accounting. |
| **C9** | **Mediated Adversarial Harness Kernel** | **Dungeness** (standalone or inside an enclosing verifier) | **Untrusted** Docker harness (`dungeness-command-v1`) | Native-protocol policy firewall + crash-durable dual ledger | **Core niche:** attested evaluation of generalizable agent harnesses (swarms, handoffs, routers, memory) on held-out or seeded tasks under controlled spend and time. |

> [!TIP]
> **Problem-Routing Criterion:** Route static single-artifact challenges (where *how* a candidate solution was discovered requires no attestation) to **`C7` (Static Candidate Submission)**. Route dynamic harness evaluations (where the *agent policy itself* must generalize to held-out, seeded, or multi-stage tasks under an attested clock and budget) to **`C9` (Dungeness)**.

---

## 2. Three-Plane Runtime Kernel

Approximately 90% of Dungeness's runtime surface resides in three planes, preceded by a thin declarative manifest compiler (`src/dungeness/compiler.py`, summarized in **Appendix A**) that operators or enclosing platforms invoke to materialize a run:

| Plane | Primary Repository Modules | Core Architectural Responsibility |
| --- | --- | --- |
| **Plane 1: Sandbox & Isolated Bridges** | `src/dungeness/compiler.py`, `src/dungeness/execution/`, `adapters/harbor/`, `agents/common/` | Materializes per-run Docker Compose topologies across isolated internal bridges, drops Linux capabilities, segregates volume mounts, and executes [`dungeness-command-v1`](command-harness.md). |
| **Plane 2: Native-Protocol Policy Gateway** | `services/gateway/gateway.py`, `gateway_runtime.py`, `gateway_request_policy.py`, `gateway_models.py`, `gateway_auth.py`, `gateway_stream.py`, `gateway_security.py` | Enforces native-protocol request schemas (blocking provider-hosted tools and opaque server-stored state), serves assigned problem files, injects credentials, filters literal secret echoes, and gates terminal SSE frames on ledger settlement. |
| **Plane 3: Dual Ledger & Candidate Graders** | `services/gateway/gateway_usage.py`, `gateway_pricing.py`, `gateway_provider_cost.py`, `verifiers/` | Tracks `normalized_usd` and `billed_usd` with write-ahead crash latches, records metered in-run evaluation snapshots, and executes zero-network post-run clean verification. |

---

## 3. Plane 1: Container Sandbox, Isolated Bridges & Harness Contract

### 3.1 Per-Run Container & Network Topology

Each run executes as an independent single-trial Docker Compose project (`n_attempts: 1`, `n_concurrent_trials: 1`) with no published host ports and no shared network names across runs. Both internal bridges **MUST** configure Docker `gateway_mode_ipv4=isolated` and `gateway_mode_ipv6=isolated` (requiring Linux Docker Engine `>= 29.1.3`), stripping the bridge's host-facing gateway IP so containers cannot reach wildcard host listeners without mutating host `iptables`. See [network isolation](network-isolation.md).

```mermaid
flowchart LR
    subgraph Host["Execution Host / Disposable Zero-Egress Worker VM"]
        subgraph NetA["Bridge: agent_internal (gateway_mode_ipv4/v6 = isolated, no host IP)"]
            Main["main (Untrusted Harness) — drop NET_RAW/NET_ADMIN, rw /workspace/repo"]
            Scorer["dev-scorer (:8090, optional) — POST /score, isolated candidate UIDs"]
        end

        subgraph NetP["Bridge: problem_internal (gateway_mode_ipv4/v6 = isolated, no host IP)"]
            Prob["problem (:8091, optional) — ro rootfs, cap_drop ALL, ro task.json + files/"]
        end

        GW["gateway (:8080) — cap_drop ALL, ip_forward=0, ro credentials, rw usage/"]

        subgraph Net0["Network: none (Post-Run Clean Phase)"]
            Final["Final Verifier — clean checkpoint + evaluator.lock.yaml + allowed_paths"]
        end

        Main -->|"HTTP :8080 (/model/*, /task)"| GW
        Main -->|"POST :8090/score"| Scorer
        Scorer -->|"POST :8080/internal/events"| GW
        GW -->|"GET :8091/task*"| Prob
    end

    GW -->|"external_egress (HTTPS or DUNGENESS_MODEL_HTTPS_PROXY)"| Up["Pinned Provider Origins or Credential Broker"]
```

### 3.2 Hard Isolation Invariants

1. **Non-Routing L7 Gateway:** Although `gateway` attaches to `agent_internal`, `problem_internal`, and `external_egress`, it drops `ALL` Linux capabilities, runs with `read_only: true` and `no-new-privileges`, and enforces `net.ipv4.ip_forward=0` and `net.ipv6.conf.all.forwarding=0`. Packets cannot route across interfaces at L3/L4.
2. **Volume & Secret Segregation:** Staged credential files (`0600`) and the `usage/` volume (`.event-token`, `summary.json`, `events.jsonl`, `passing-candidates/`) **MUST NEVER** mount into `main` or `problem`.
3. **Environment Scrubbing:** The launcher strips ambient provider and harness variables (`ANTHROPIC_*`, `CLAUDE_*`, `CLAUDECODE*`, `AWS_*`, `TYPESAFE_*`, `MAX_THINKING_TOKENS`, `DISABLE_PROMPT_CACHING`) before Compose invocation. Inside `gateway`, ambient proxy variables are ignored; only explicit `DUNGENESS_MODEL_HTTPS_PROXY` (`http://host:port` without userinfo, path, or query) is honored.
4. **Concurrent Run Verification:** `make check-run-isolation` boots two simultaneous run topologies alongside host canary listeners to verify cross-run isolation, host-listener unreachable guarantees, raw-socket denial, and dual-stack forwarding prohibition.

### 3.3 `dungeness-command-v1` & Assigned Problem Service

- **Harness Bootstrap (`DUNGENESS_TASK`):** The command adapter invokes `execution.entrypoint` inside `main` with `DUNGENESS_TASK` set to a JSON payload containing `{instruction, workspace: "/workspace/repo", models: [{provider, api, request_model, base_url, ...}], resume}` and placeholder API keys (`"testbed"`). All compilers, theorem provers, document parsers, and agent runtimes are baked into the solver image at build time.
- **In-Container Helper Utilities (`agents/common/`):**
  - `evaluate [--json] [PATH]`: Sends single-file bytes or a directory TAR archive to `DEV_SCORER_URL/score` (`1800s` client timeout). Parallel workers can pass private candidate paths without overwriting `/workspace/repo`.
  - `run-status`: Queries remaining model budget, evaluation budget, and wall-clock time from `gateway`.
  - `candidate-state {save|restore|list}`: Manages local workspace candidate snapshots.
- **Exit Codes & Continuation:** Exit `0` triggers container teardown and Final Clean Verification. Exit `75` requests continuation, invoking `execution.resume_entrypoint` in the preserved container if `runtime.continuation.max_resumes` and remaining wall-clock permit. Any other non-zero exit records a failed run.
- **Assigned Problem Service (`problem:8091`):** Tasks declaring `problem_service: {context, sha256}` serve canonical UTF-8 `task.json` (SHA-256 verified both at compile time and on every `gateway` `GET /task` read) together with up to `64` immutable attachments (`<= 32 MiB` per file, `<= 256 MiB` total) at `/task/files/<name>` and release-scoped aliases `/<slug>[/<release>]/{description,knowledge-base,resources/<id>}` with full byte-length/digest checks and `X-Content-Type-Options: nosniff`. See [assigned resources](problem-service.md).

---

## 4. Plane 2: Native-Protocol Policy Gateway

`services/gateway/` (Starlette + Uvicorn + `httpx`) validates and proxies **native upstream wire protocols** without cross-protocol translation layers, preserving provider-specific reasoning blocks, prompt-cache TTL controls, and context-compaction endpoints. See [gateway design](../services/DESIGN.md) and [request policy](gateway-request-policy.md).

### 4.1 Request Admission & Streaming Pipeline

```mermaid
sequenceDiagram
    participant A as Harness (main)
    participant G as Gateway Firewall & Queue
    participant L as UsageLedger (summary.json + events.jsonl)
    participant U as Fixed Provider Origin

    A->>G: POST /model/{route}/v1/{operation} (placeholder key "testbed")
    G->>G: 1. Validate method, query, <=8 MiB JSON, <=64 depth, headers & native schema
    G->>G: 2. Check allowed_models, pricing.yaml, credential expiry & bounded_requests
    alt Policy or Schema Rejection (HTTP 400 / 403 / 404)
        G-->>A: Safe structural diagnostic (upstream_request_sent=false, 0 debit)
    else Admissible Request
        G->>L: wait_for_model_slot (FIFO <=16 waiters, <=30s) -> admit_model()
        L->>L: Persist model_inflight[req_id] to summary.json BEFORE upstream send
        G->>U: Native payload + injected provider authentication headers
        loop Stream Response (64 KiB chunks, monotonic <=3600s deadline)
            U-->>G: Response chunk
            G->>G: SecretFilter + MAX_RESPONSE_BYTES + CompletionBarrier (holds terminal SSE)
            G-->>A: Redacted content delta
        end
        U-->>G: Upstream EOF or Provider Error
        G->>L: finalize(): pre-gen rejection OR usage (+ <=20s OpenRouter cost lookup) -> debit & free slot
        G-->>A: Flush CompletionBarrier.settled() terminal SSE frame
    end
```

### 4.2 Registered Access Routes (`services/gateway/model-access.json`)

| Access Route (`provider`) | Supported Operations | Authentication Recipe | Ledger Basis | Protocol & Policy Notes |
| --- | --- | --- | --- | --- |
| `openai` | `responses`, `chat/completions`, `embeddings`, `models` | `Bearer $OPENAI_API_KEY` | `normalized_usd` | Supports local `shell` (`environment: {type: "local"}`), `apply_patch`, `reasoning.effort`. |
| `openai-chatgpt` (`chatgpt`) | `responses`, `responses/compact` | `Bearer <access_token>` + `chatgpt-account-id` | `normalized_usd` (`billed: false`) | Stages only `{access_token, account_id}`; forwards `originator` and attestation headers. |
| `anthropic` | `messages`, `messages/count_tokens`* | `x-api-key: $ANTHROPIC_API_KEY` | `normalized_usd` | Supports `thinking`, `output_config.effort`, `5m` and `1h` `cache_control`. |
| `claude-subscription` | `messages`, `messages/count_tokens`* | `Bearer $CLAUDE_ACCESS_TOKEN` | `normalized_usd` (`billed: false`) | Checks `CLAUDE_ACCESS_TOKEN_EXPIRES_AT` before admission. |
| `openrouter` | `responses`, `chat/completions`, `completions`, `messages`, `models` | `Bearer $OPENROUTER_API_KEY` | **`billed_usd`** (`usage.cost` / lookup) | Requires `TESTBED_OPENROUTER_INFERENCE_ONLY=1`; enforces uniform `5m`/`1h` cache TTL. |
| `google` | `generateContent`, `streamGenerateContent`, `models` | `x-goog-api-key: $GEMINI_API_KEY` | `normalized_usd` | Native Gemini REST transport; preserves `thoughtSignature`. |
| `google-vertex` | `generateContent`, `streamGenerateContent`, `models` | `Bearer $VERTEX_ACCESS_TOKEN` + `x-goog-user-project` | `normalized_usd` | Checks `VERTEX_ACCESS_TOKEN_EXPIRES_AT` before admission. |
| `xai` | `responses`, `chat/completions`, `models` | `Bearer $XAI_API_KEY` | `normalized_usd` | OpenAI-compatible usage parser; permits `x-grok-conv-id`. |
| `amazon-bedrock-runtime` | `responses` | `Bearer $AWS_BEARER_TOKEN_BEDROCK` | `normalized_usd` | Bedrock OpenAI-compatible Responses endpoint. |
| `amazon-bedrock-claude` | `messages`, `messages/count_tokens`* | `x-api-key: $AWS_BEARER_TOKEN_BEDROCK` | `normalized_usd` | Bedrock Anthropic Messages endpoint (`anthropic-version: 2023-06-01`). |
| `typesafe` | `systemone` | `Bearer $TYPESAFE_API_KEY` | 9-decimal `normalized_usd` | Structured single-question JSON contract (no chat history); `429`/`529` pre-gen handling. |

*\*Note: `messages/count_tokens` is registered on Anthropic-protocol routes so the firewall can deterministically reject un-metered token-counting requests with `model_operation_unsupported` prior to slot acquisition. All `GET .../models` routes answer locally from `pricing.yaml` intersected with the run's `allowed_models` without upstream traffic.*

### 4.3 Fail-Closed Request Firewall (`gateway_request_policy.py`, `HISTORY_SCHEMA_VERSION = 3`)

1. **Structural Bounds:** Requests exceeding `8 MiB` or JSON nesting depth `64` (`16` within tool schemas) are rejected before parsing into upstream dispatches.
2. **Closed Control Allowlists:** Unknown top-level or nested keys, unapproved beta headers or query parameters, `:online` model suffixes, provider fallback arrays, `background: true`, and unpriced `service_tier` overrides fail closed with `HTTP 400`.
3. **Local-Only Tool Execution:** Rejects provider-executed web search, web fetch, remote MCP servers, hosted file search, provider code interpreters/shells, and hosted computer-use tools. Permits client-executed `function`, `custom`, `namespace`, `shell` (*only* when `environment: {type: "local"}`), and `tool_search` (*only* when `execution: "client"`), requiring `allowed_callers: ["direct"]` when specified. Tool names and prompt text are treated strictly as opaque user data rather than keyword-filtered.
4. **Stateless Auditable Transcripts:** Rejects `previous_response_id`, server-side `conversation` handles, prompt templates, and remote media URLs so 100% of prompt context appears in `usage/events.jsonl`. Signed or encrypted provider reasoning items (`reasoning`, `thinking`, `redacted_thinking`, `thoughtSignature`) **MUST** be replayed unmodified.
5. **Modality & Generation Caps:** Current policy admits text and local-tool content blocks only (image, PDF, and audio inputs return a correctable pre-admission `HTTP 400` with `upstream_request_sent: false`). When `bounded_requests: true`, `max_output_tokens` is capped at `65,536` (defaulting to `16,384` if omitted).
6. **Zero-Leak Structural Diagnostics:** `HistoryPolicyError` reports only the structural JSON path (e.g., `input[12].content[0].type`), rule identifier, and sorted field index—never echoing unknown key names, prompt substrings, or credential values.

### 4.4 Concurrency, Stream Settlement & Harness Error Contract (`error_schema_version: 1`)

- **Slot Queue & Deadlines:** `DUNGENESS_MAX_PARALLEL_REQUESTS` (`1..64`, default `4`) bounds simultaneous upstream calls, fronted by a `16`-waiter FIFO queue (`30s` wait timeout yielding retryable `HTTP 429`). Admitted streams run under a monotonic `3,600s` total request deadline (`30s` connect timeout, no short inter-token timeout). If the harness disconnects mid-stream, `gateway_runtime.py` detaches and drains the upstream response in the background so token usage still settles.
- **Completion Barrier:** `CompletionBarrier` (`gateway_stream.py`) holds back terminal SSE frames (`response.completed`, `message_stop`, final `finish_reason` chunks, `[DONE]`) until `finalize()` commits the ledger debit and releases the concurrency slot, preventing race conditions where a harness reads stale `run-status` spend immediately after receiving its final token.
- **Machine-Readable Recovery Matrix (Gateway never auto-retries inference):**
  - `run_action: "continue"`, `retryable: false` (schema/modality/history rejection, or interrupted stream after partial output) — repair the request payload; do not resend unchanged.
  - `run_action: "continue"`, `retryable: true` (queue timeout `429`, pre-send transport failure, or validated zero-token `429`/`529` `provider_rate_limited`) — honor `Retry-After` with bounded backoff.
  - `run_action: "stop"`, `retryable: false` (budget, token, or request cap reached; expired/missing credentials; `model_accounting_incomplete`) — cease model requests, collect in-flight evaluations, and preserve the best candidate for clean verification.

---

## 5. Plane 3: Crash-Durable Dual Ledger & Candidate Grading

### 5.1 Dual Cost Accounting (`gateway_runtime.py:finalize()`)

Given the pinned reference schedule `services/gateway/pricing.yaml`, observed usage vector $u$, and active tier rate vector $r(u)$:

$$\text{normalized\_usd} = \operatorname{round}\!\left(\sum_{k} u_k \cdot r_k(u),\; p\right) \quad (p = 9 \text{ for TypeSafe},\; 6 \text{ otherwise})$$

$$\text{billed\_usd} = \begin{cases} c_{\text{openrouter}}(\text{inline } \texttt{usage.cost} \text{ or HTTPS generation lookup} \le 20\text{s}) & \text{route} = \text{openrouter} \\ 0.0 & \text{transport\_not\_sent} \\ \texttt{null} & \neg\text{billed} \lor \text{text\_only} \\ \text{normalized\_usd} & \text{otherwise} \end{cases}$$

$$\text{budget\_usd} = \begin{cases} \text{billed\_usd} & \text{route} = \text{openrouter} \\ \text{normalized\_usd} & \text{otherwise} \end{cases}$$

Separating `normalized_usd` from `billed_usd` ensures scientific comparability across API keys, flat-rate subscriptions (`billed: false`), and aggregator routes while still enforcing real cash spend ceilings on OpenRouter.

### 5.2 `UsageLedger` State & Crash-Safety Latch (`gateway_usage.py`)

- **Actual-Spend Cutoff Semantics:** `admit_model()` admits new requests while `usd_limit - budget_usd_spent > 0` without pre-call dollar reservations (`model_inflight[request_id] = 0.0`; pre-call token holds apply only when `MAX_MODEL_TOKENS` is active under `bounded_requests: true`). Concurrent in-flight calls complete naturally and may overshoot `MAX_MODEL_USD` by at most the cost of the final in-flight wave.
- **Write-Ahead In-Flight Persistence:** `admit_model()` atomically persists `model_inflight[request_id]` to `usage/summary.json` **before** opening the upstream HTTP request. If `finish_model(accounted=False)` executes (e.g., stream truncated without usage or unrecovered OpenRouter cost lookup), or if `_reload()` after a gateway container restart finds `summary.json` behind `events.jsonl` or *any* surviving `model_inflight` entry, `model_accounting_incomplete` latches `True` permanently—blocking all further admissions so container restarts can never erase un-metered spend.

### 5.3 Two-Stage Candidate Grading & Evidence Layout

1. **In-Run Metered Evaluator (`dev-scorer:8090`, optional):**
   - `evaluate` submits candidate bytes or a TAR archive over `agent_internal` to `POST /score`. Multi-slot evaluator bundles isolate concurrent builds using a bounded semaphore, per-evaluation `0700` scratch directories, distinct unprivileged UIDs (`20000 + slot`), `prlimit` resource caps, and process-group teardown.
   - **Passing-Candidate Snapshots:** When configured for authoritative in-run retention, `dev-scorer` atomically writes validated candidates to `usage/passing-candidates/<candidate_sha256>.json` (`<= 8 MiB`, `<= 2,000` files) so enclosing verifiers can recover the best passing artifact even if the harness later corrupts `/workspace/repo` before timeout.
   - **Event Collector & Fallback Caveat:** `dev-scorer` posts `evaluation.completed` (`score`, `metrics`, `candidate_sha256`) to `POST http://gateway:8080/internal/events` authenticated by `x-dungeness-event-token` (`2s` timeout), stamping an integer `sequence` and cumulative `normalized_usd`. If the collector times out, the sidecar appends `sequence: null` under `flock` directly to `usage/events.jsonl` (see [evaluation events](evaluation-events.md) and **Extension D** in §8.4).
2. **Post-Run Final Clean Verifier (`network_mode: none`):**
   - Executes after `main` terminates in a fresh container with zero network interfaces, overlaying **only** `candidate.allowed_paths` onto a clean checkout of the starting checkpoint plus `evaluator.lock.yaml`-pinned grading files.
3. **Canonical Run Directory (`runs/<namespace>/<run-id>/`):**
   - `record.json`: non-secret configuration (`sources`, `resolved`, `generated`, `launcher`), execution status, usage totals, and verified metrics.
   - `usage/`: `.event-token`, `events.jsonl` (append-only canonical trace), `summary.json` (derived atomic snapshot), and optional `passing-candidates/`.
   - `harbor/`: raw trial logs and container execution artifacts.

---

## 6. Enclosing Platform Interface & Operational Envelope

Dungeness records execution evidence; an enclosing manager or hosted verification service owns user authentication, problem assignment, host isolation, release attestation, and leaderboard publication. See [runtime contract](runtime-contract.md).

### 6.1 Enclosing Lifecycle & Clock Separation

- **Stateless Introspection:** Enclosing managers probe `./dungeness capabilities` (`runtime-contract.json`) and `./dungeness providers [--details]` without workspace initialization or live credentials.
- **Two-Phase Clock Separation:** Hosted platforms separate **preparation time** (queueing, static/LLM harness audits, Docker image builds, worker VM boot) from **active research time**. The harness research clock starts only when container setup completes and `agent_execution` begins, and stops before post-run clean verification. Score-vs.-time and score-vs.-spend curves join `usage/events.jsonl` records carrying integer `sequence` numbers against the `agent_execution` window.
- **Release Digest Pinning:** Reproducible hosted deployments pin the clean Dungeness Git commit SHA (`export_runtime.py` `RUNTIME_SOURCE.json`), verifier code digest, problem-package digest, execution image digest, and track limits before admitting runs.

### 6.2 Reference Operational Limits

| Parameter | Runtime Bound | Architectural Rationale |
| --- | --- | --- |
| **Declared models per run** | `1..16` (commonly `1..16` routes/models) | Bounds local discovery state and per-run credential staging. |
| **Parallel model requests** | `1..64` (`4` default) + `16` FIFO waiters (`30s` wait) | Prevents socket exhaustion; shared FIFO means long reasoning calls can head-of-line block fast workers unless sub-limited (§8.2). |
| **Request / generation size** | `<= 8 MiB` JSON body, depth `<= 64`, `<= 3,600s` stream | Bounds gateway memory while accommodating long reasoning streams (`<= 65,536` output tokens when `bounded_requests: true`). |
| **Assigned problem files** | `<= 64` files, `<= 32 MiB` each, `<= 256 MiB` total | Double-SHA-256 verified across compile time and `problem:8091` reads. |
| **Candidate upload (`dev-scorer`)** | Problem-configured (typically `<= 16 MiB` payload) | Parallel evaluation slots require container RAM >= $N \times \text{slot\_limit} + \text{headroom}$. |

---

## 7. Platform & Provider Policy Clauses (`CLAUSE-01`..`05`)

Because Dungeness mediates real upstream model providers under competitive or research benchmarks, its architecture enforces five policy-driven controls:

| Clause ID | Upstream / Benchmark Constraint | Operational Failure Mode | Architectural Control |
| --- | --- | --- | --- |
| **`CLAUSE-SUB-01`** | **Subscription Client-Binding Terms** | Consumer coding subscriptions bind tokens to vendor CLIs and prohibit arbitrary third-party API multiplexing; shared cloud egress IPs trigger anti-abuse revocations. | Isolate subscription routes (`openai-chatgpt`, `claude-subscription`) with explicit `billed: false` accounting, stage minimal token fields only, preserve client attestation headers, and support per-route administrative disablement. |
| **`CLAUSE-AUP-02`** | **Provider Dual-Use / Cryptanalysis Filters** | Automated safety classifiers on frontier APIs can refuse benign number-theory, lattice, coding-theory, or security benchmarks mid-run without researcher exemptions. | Decouple harness execution from any single vendor via multi-provider `model-access.json` pools (including open-weight and non-frontier specialist routes), bake local symbolic/solver tools into harness images, and classify zero-token upstream refusals without corrupting ledger state. |
| **`CLAUSE-AGG-03`** | **Aggregator Account-Level Plugin Injection** | OpenRouter account settings can silently inject hosted web-search plugins even when omitted from request JSON. | Refuse OpenRouter startup unless the operator disables account-wide plugins and sets `TESTBED_OPENROUTER_INFERENCE_ONLY=1`; reject all request-level `plugins` arrays and `:online` suffixes. |
| **`CLAUSE-FAIR-04`** | **Fixed-Clock Rate-Limit Fairness** | Under short wall-clock limits, a solver's private organizational Tier-5 rate limit buys higher throughput than a peer's Tier-1 key. | Ranked fixed-clock evaluations **SHOULD** supply shared platform-controlled credential pools with zero silent cross-account fallback and filter comparisons by declared clock and spend caps. |
| **`CLAUSE-HARNESS-05`** | **Problem-Scoped Harness Constraints** | Public fixed-instance problems require anti-hardcoding audits, whereas held-out or seeded tasks are needlessly slowed or over-constrained by source heuristics. | Scope any static or automated harness constraints to `(problem_version, constraint_id)` in the enclosing verifier rather than hard-coding global source restrictions inside Dungeness. |

---

## 8. Target Architecture Extensions

The following extensions harden Dungeness for multi-tenant hosted execution, high-concurrency agent swarms, and richer harness-architecture benchmarks while preserving the `dungeness-command-v1` contract:

### 8.1 Extension A — Zero-Secret Brokered Credential Mode
- Add a compile-time `brokered` model-access mode in which `gateway` holds **zero upstream provider credentials**—receiving only a short-lived, single-run capability token (`DUNGENESS_RUN_CREDENTIAL`) and an internal `https://` broker endpoint (`DUNGENESS_BROKER_URL`).
- `gateway` retains full native-protocol validation and dual-ledger accounting locally, then forwards validated requests (and OpenRouter cost lookups) to `<broker>/v1/routes/<route>/<operation>` with `x-openrsi-run-credential`.
- An off-VM **Standing Injector** authenticates the run grant against an isolated **Credential Vault** over mTLS, injects real provider headers toward fixed upstream origins (refusing HTTP redirects), and runs a chunk-boundary-safe sliding-window secret redactor on the response stream. Pre-dispatch broker refusals (`x-openrsi-broker-refusal` on `401`/`403` revoked grant or `503` transient vault outage) settle cleanly at `0` tokens with `transport_not_sent = True` and `accounting_complete = True`.

### 8.2 Extension B — Swarm-Resilient Gateway Envelope
- **Bounded Fallback Settlement:** Replace single-drop `model_accounting_incomplete` run termination with a bounded worst-case token/USD fallback debit for up to $K$ un-receipted upstream stream drops, latching `stop` only if un-receipted drops exceed $K$.
- **Per-Route Concurrency & Prompt Holds:** Raise total gateway concurrency to `32–64` with event-driven slot wakeups and **per-route concurrency sub-limits** so slow deep-reasoning calls cannot starve fast parallel worker models. Record estimated prompt-input USD in `model_inflight` at admission to bound concurrent tail budget overrun.
- **Worker Attribution & Sampling Primitives:** Accept an optional `x-dungeness-agent` sub-agent identifier stamped onto `usage/events.jsonl`, expose per-route rate-limit/refusal counters in `run-status`, and admit pure-inference sampling fields (`n > 1`, `logprobs`, `seed`, `count_tokens`, and priced image inputs) while keeping server-hosted tools and `previous_response_id` blocked.

### 8.3 Extension C — Composable Harness Evaluation Primitives
To evaluate general harness architectures systematically without embedding agent logic in the TCB, Dungeness and its problem packages expose four composable evaluation primitives:
1. **Shared-Envelope Parallelism:** Fixed-clock, fixed-normalized-budget run configurations paired with single-worker baselines and per-worker (`x-dungeness-agent`) ledger attribution to measure parallel search efficiency.
2. **Enforced Episodic Stage Boundaries ($K$-Stage Resets):** Multi-episode execution that tears down container memory and raw transcripts at stage boundaries, carrying forward *only* `candidate.allowed_paths` plus a byte-bounded handoff artifact and optional per-stage model/effort schedules.
3. **Isolated Routing Hooks:** Reference-agent task harnesses that delegate model and reasoning-effort selection to a solver-supplied routing policy (`network_mode: none`, bounded decision latency) over a priced multi-model pool.
4. **Progressive Stateful Task Streams:** `problem_service` state transitions (`POST /task/advance`) that unlock sequential dependent milestones after verified intermediate progress, measuring per-turn prompt-token scaling and context-compaction efficacy (`responses/compact`).

### 8.4 Extension D — Gateway-Mediated Stateless Evaluator (`POST /evaluator/score`)
- **Threat Eliminated:** In the current topology, `dev-scorer` sits directly on `agent_internal` and—when retaining passing snapshots—mounts `usage/` read-write alongside `.event-token`. Because `dev-scorer` compiles and runs untrusted candidate code, any sandbox escape inside `dev-scorer` threatens ledger integrity, and `2s` event-callback timeouts produce `sequence: null` records omitted from timing curves.
- **Target Topology:** Move `dev-scorer` off `agent_internal` onto **`problem_internal` only**, with **zero `usage/` mount and zero `.event-token`**. Point `DEV_SCORER_URL` inside `main` to `http://gateway:8080/evaluator` (transparent to `evaluate`).
- **Opaque-Byte Proxy & In-Process Commit:** `gateway` exposes `POST /evaluator/score`, streaming raw candidate bytes directly to `http://dev-scorer:8090/score` (**never** unpacking TAR archives inside `gateway`), enforcing payload size, submission count, and `Semaphore(MAX_PARALLEL_EVALUATIONS)` centrally, popping and SHA-256-verifying any returned `retained_candidate` payload to write `usage/passing-candidates/<sha256>.json`, and committing `evaluation.completed` in-process via `UsageLedger.ingest()` with a guaranteed monotonic integer `sequence`.

### 8.5 Standing Off-Host Gateway & MicroVM Convergence
- For trusted multi-tenant cloud workloads, Plane 2 (`gateway`) and the credential Injector converge into a standing off-host multi-tenant broker while Plane 1 schedules trials onto warm microVM pools (e.g., Kata or Firecracker) with optional GPU/open-weights worker tiers and standardized rollout trajectory export for post-training pipelines.

---

## 9. Core Invariant Checklist

1. **Bridge & Routing Isolation:** `agent_internal` and `problem_internal` **MUST** set `gateway_mode_ipv4=isolated` and `gateway_mode_ipv6=isolated`; `gateway` **MUST** drop `ALL` capabilities and keep IPv4/IPv6 forwarding disabled (`0`).
2. **Mount Hygiene:** Credential files and `usage/` **MUST NEVER** mount into `main` or `problem` (and **SHOULD** be removed from `dev-scorer` via Extension D); `gateway` **MUST NEVER** unpack candidate TAR archives.
3. **Firewall Ordering:** Transport bounds, header allowlists, and native request schemas **MUST** be validated *before* acquiring a `UsageLedger` concurrency slot or opening an upstream connection.
4. **Write-Ahead Ledger Latch:** `model_inflight[request_id]` **MUST** flush to `usage/summary.json` prior to upstream dispatch; surviving `model_inflight` entries after a gateway restart **MUST** latch `model_accounting_incomplete = True`.
5. **Zero-Generation Refusal Settlement:** Pre-dispatch broker refusals and validated zero-token upstream `400`/`429`/`529` responses **MUST** settle at `0` tokens with `accounting_complete: true` without poisoning subsequent calls.
6. **Stream Settlement Barrier:** Response chunks **MUST** pass through `SecretFilter`, and terminal SSE completion frames **MUST** be held by `CompletionBarrier` until `finalize()` records spend and frees the slot.
7. **Authoritative Grading:** Official candidate validity and scores **MUST** derive solely from hash-verified `usage/passing-candidates/<sha256>.json` snapshots or the post-run `network_mode: none` clean verifier overlaying `candidate.allowed_paths` onto the pinned checkpoint and `evaluator.lock.yaml`.

---

## Appendix A. Standalone CLI Manifest Frontend (`src/dungeness/`)

When operators run `./dungeness` directly (rather than through an enclosing platform that generates ephemeral configs programmatically), `src/dungeness/compiler.py` resolves a small declarative YAML/JSON manifest graph into a temporary Harbor Compose render and a persistent `runs/<namespace>/<run-id>/record.json`. See [Record and Execution Design](../DESIGN.md) for full field schemas.

- **Universal Record Envelope & Identity:** Every manifest carries `{schema_version: 1, type, namespace, id, created_at, published_at, labels, relations, data}`. Logical identity is strictly the tuple `(type, namespace, id)`—serialized in cross-references as `<type>:<namespace>/<id>`—and is never inferred from filesystem paths.
- **Namespace Resolution Precedence:** `--namespace` CLI flag $\rightarrow$ `DUNGENESS_NAMESPACE` $\rightarrow$ `dungeness init` user configuration $\rightarrow$ error. Standard prefixes: `system/dungeness` (trusted runtime policies/services/adapters), `projects/dungeness` (maintained definitions), `public/github/<org>/<repo>`, `public/<project>`, and `users/<name>`.
- **Core Record Graph:**
  - `problem` (stable objective and `minimize`/`maximize` metric) $\leftarrow$ `task` (instruction, `interfaces.<iface>.{candidate.allowed_paths, verifier}`, `problem_service`, resource limits).
  - `run-spec` binds qualified `{task, agent, checkpoint}` references to `model_access`, `budget`, `initialization: {checkpoint | scaffold}`, and `runtime` (`agent_timeout_sec`, `continuation`), compiling into one isolated `run`.
  - `experiment` expands a full-factorial YAML matrix into ordinary sequential `run-spec` manifests (`dungeness experiment create` / `run`); `claim` records pre- or post-registered estimands alongside an experiment without coupling to execution.
