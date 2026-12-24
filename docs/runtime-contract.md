# Runtime compatibility contract

`runtime-contract.json` is the public capability declaration for a pinned
Dungeness runtime. Consumers may read it directly without importing internal
modules or starting a gateway. `./dungeness capabilities` prints the same JSON
without credentials, Docker, user configuration or model calls.

The declaration has `schema_version: 1`, `runtime: "dungeness"`, and a list of
versioned capability names. Consumers reject unsupported schema versions and
missing required capabilities, and may ignore additional fields and unknown
capabilities. Breaking a capability's semantics requires a new capability name;
additive changes do not require an envelope version change.

| Capability | Guaranteed behavior |
| --- | --- |
| `command-harness-v1` | A `dungeness-command-v1` agent executes its entrypoint in the sandbox; submitted code cannot select host Python imports. |
| `run-model-access-v1` | The run spec selects the permitted model set and gateway model limits and concurrency policy. |
| `actual-spend-admission-v1` | Shared actual-spend admission cutoff with bounded simultaneous requests and a bounded wait queue; completed in-flight calls may overshoot. Existing bounded-mode token admission, opt-in output limits and unresolved-usage blocking remain enforced. |
| `bounded-token-admission-v1` | When bounded mode and an explicit token cap are enabled, admission retains conservative in-flight token holds independently of dollar spending. |
| `priced-model-requests-v1` | Requests are validated against declared models and trusted price configuration. |
| `cache-duration-accounting-v1` | Native Messages usage distinguishes five-minute and one-hour cache writes; missing duration evidence blocks settlement. |
| `command-exit-status-v1` | The command adapter uses Harbor's `return_code`; unsuccessful harness exits cannot silently become success. |
| `rejected-request-accounting-v1` | Recognized pre-generation rejection responses settle with zero tokens and release simultaneous request slots; ambiguous failures are not treated as free success. |
| `assigned-problem-service-v1` | A pinned read-only task service and declared attachments/resources are accessible through the gateway; attachment integrity and path constraints are checked during compilation. |
| `gateway-mediated-evaluator-v1` | The development scorer runs statelessly on `problem_internal` without the `usage` mount or event token and must declare `SIDECAR_CONTRACT = "stateless-evaluator-v1"` (reporting `{"status": "ok", "contract": "stateless-evaluator-v1"}` on `/healthz` and returning `retained_candidate` on `status` in `{"ok", "valid"}`); the gateway mediates `/evaluator/status` and `/evaluator/score`, enforcing submission and concurrency caps and committing ordered evaluation events and retained passing candidates. |
| `optional-model-token-limit-v1` | An explicit null model-token cap disables that ceiling while preserving USD and execution limits and token accounting. |
| `declarative-scaffolds-v2` | Trusted schema-v2 scaffolds declare candidate files, support files and checked text edits without problem-specific compiler code or executable host hooks. |
| `model-provider-registry-v1` | `dungeness providers` reports access-route IDs from the gateway's actual registry, including trusted runtime extensions, without credentials or model calls. The command and capability names remain unchanged. |
| `model-credential-inputs-v1` | `dungeness providers --details` describes credential inputs from the registry; `dungeness.credential_access` describes and stages explicit inputs privately. Newly compiled runs include managed file-credential snapshots and cleanup. |
| `validated-access-selection-v1` | Per-run model access choices (`provider`, or compatible `endpoint` and `authentication`) are validated against the trusted registry at compilation and gateway startup; `DUNGENESS_ACCESS_SELECTION` carries validated choices and `providers --details` exports `access_policy` with its SHA-256 digest. |
| `google-native-protocol-v1` | Google routes (`api: google-genai`) forward native `generateContent` and `streamGenerateContent` requests and responses without OpenAI translation, preserving native parts, function calls and thought signatures. |
| `package-runner-v1` | `dungeness run-package` validates pinned `openrsi-problem-v1` package specs, enforces host capacity without clamping, isolates the harness, and grades a frozen candidate snapshot. |
| `package-interactive-eval-v1` | `dungeness run-package` supports opt-in interactive evaluation over `problem_internal` mediated by the gateway and host-side cancellable evaluation slots. |
| `package-split-dev-final-v1` | `dungeness run-package` supports `--phase {all,harness,final-score}` and split dev/final evaluation (`interactive_evaluation.mode = "dev"` with non-reserved `final_scorer_env` applied strictly to final grading). |
| `package-explicit-final-select-v1` | `POST /evaluator/select-final` verifies a candidate digest against a run-local retained passing candidate without unpacking archives in the gateway and atomically records `usage/final-submission/selection.json`. |

This declaration is a compatibility interface, not a security attestation.
Consumers must still select a trusted runtime revision and verify that the
checkout matches their pin. It must never be loaded from a submitted harness.
The capability file is committed and included in runtime exports. Existing
run-spec, command-agent, gateway and record schemas remain unchanged.

`./dungeness providers` returns `{"schema_version": 1, "runtime": "dungeness",
"providers": [...]}`. The historical `providers` field contains access-route IDs;
see [model-access terms](model-access.md). Consumers use it to check route
availability for their selected runtime instead of maintaining a second
allowlist. It describes implemented routes, not credential validity, model
prices or operator-dependent features such as OpenRouter inference-only routing.
Configure extensions only in the trusted runtime; harnesses must not supply or
replace that registry.

With `--details`, the same envelope adds:

- `access_policy`: the derived public endpoint/transport/operations/authentication
  policy (`schema_version: 1`, `routes`, and `sha256` digest of the trusted registry).
- `access_routes`: a list of objects with `id`, `upstream`, `authentication`,
  `operations` and `credential_inputs`. Input descriptions have `schema_version: 1`,
  `environment` (gateway field to host input name), and `files` (host input name
  to `gateway_env`, `mount_path` and selected JSON `paths`).

No source-file paths, credentials or current account state are discovered.
See the [integration guide](integrating-model-access.md) for the Python interface,
mounting, lifetime and failure behavior. The compiler's
`x-dungeness-credential-files` metadata is additive; existing
`x-dungeness-credential-env` selectors and gateway paths are preserved.

## OpenRSI migration

See [migration notes](migration.md) for upgrade steps and retired interfaces.

The former `ecdsa-readable-verifier-results-v1` capability was retired when the
verifier moved to OpenRSI. Its readability guarantee is tested with that package.
Update the OpenRSI adapter together with a runtime that no longer declares it.

`actual-spend-admission-v1` replaces `bounded-model-admission-v1`. Consumers
requiring the old reservation guarantee must explicitly migrate before updating
the runtime pin. Legacy run-spec fields still parse, but cannot restore dollar
reservations. Preserve actual overrun in accounting and communicate the admission
cutoff to users; see [request policy](gateway-request-policy.md#shared-model-spending-and-simultaneous-requests).

OpenRSI reads this contract through `openrsi_space.runtime_contract`. Older pinned
runtimes without the file temporarily use the existing source-marker checks,
isolated in `openrsi_space._legacy_dungeness`. A present but malformed or incomplete
declaration fails; it never falls back to those checks. No new capability may be
added to the legacy bridge. Remove it after supported deployments have moved to
contract-bearing pins.

The compatibility declaration allows internal modules to move, but it does not
remove other integration boundaries. OpenRSI still writes record collections
and uses the Dungeness CLI. Its real compiler contract tests also exercise
internal compiler helpers. Coordinate those tests and any explicit file/CLI
interface changes when extracting modules.

## Verification

Core tests cover command execution, model policy, token limits, and scaffold/task
materialization. Challenge-owned tests cover readable verifier output. Gateway
tests cover request validation, rejected-request accounting, mediated evaluation
and assigned resources.
The dedicated Harbor environment checks the adapter against the real pinned Harbor API.
See [development checks](development.md).

Before changing this contract or runtime layout, also run OpenRSI's real
compiler tests against a clean commit of the candidate runtime. From the verifier
checkout, with its dependencies installed:

```sh
OPENRSI_DUNGENESS=/path/to/clean/dungeness \
PYTHONPATH=src:/path/to/openrsi-space/src \
python -m unittest discover -s tests -p test_dungeness_contract.py
```

Those tests compile synthetic inputs without Docker, credentials or paid model
calls. They complement rather than replace a container execution smoke test
when the execution, isolation or rendering boundaries change.
