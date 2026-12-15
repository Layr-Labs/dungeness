---
name: verify-dungeness
description: Run Dungeness Runtime verification after changes to launch, gateway routing, isolation, usage, package runs, evaluator gateway, or scoring. Drive the offline Harbor fixture, package E2E probe, and seeded fault assertions.
---

Read the [feature map](features/README.md) before driving a specific feature so you pick the right verification legs and report any skipped prerequisites accurately.

# Launch

Use a local Docker engine. Use Python 3.12 and the repository's uv lock. Set these inputs before you run the loop.

- Set `DUNGENESS_VERIFY_UV_CACHE` to the local uv cache with the locked gateway, Harbor, and Google SDK packages.
- Set `DUNGENESS_VERIFY_IMAGE` to the full `sha256:…` ID of a local Linux image for the host architecture. The image must contain Python 3.12, Bash, and the exact packages in `services/gateway/requirements.txt`. The image ID and package versions must match. It builds the gateway from the checkout.
- Set `DUNGENESS_VERIFY_STOCK_ADAPTER` to the local copy of `src/openrsi_space/integrations/dungeness/stock_adapter.py` from OpenRSI Space dev commit `ac5b68b4268f94fd10d011e923526086d8973ef4`. The file must match the pinned SHA-256 digest.

Set the Docker CLI on `PATH`. On macOS, select a Docker context that shares the checkout path with its Linux VM. The loop uses the local Docker builder with image IDs as base references. Use an approved local cache for every input.

For Linux CI, a maintainer must save an Actions cache from the repository's default branch before setting `RUNTIME_VERIFY_CACHE_KEY`. Save `${{ runner.temp }}/runtime-verify` using the exact key the job will restore. The directory must contain:

- `uv/` with the locked Python 3.12 gateway, Harbor, and Google SDK packages for Linux x86-64.
- `stock_adapter.py` with the pinned source and digest described above.
- `image.tar` from `docker save` of the preloaded Linux x86-64 image described above.

Set `RUNTIME_VERIFY_IMAGE_ID` to that image's full `sha256:…` ID. The job loads the image from the archive and runs proof mode.

# Doctor

Run `python3 script/verify-runtime.py --doctor` to print the image, Docker and Compose versions, and stock adapter digest. If a Python package is absent, read its named log for the package name.

# Drive

1. Run `make verify`. Read the results for the core and Harbor tests, route discovery, run file recovery, Docker gateway isolation, scored Harbor run, pinned Google SDK, and Linux run isolation.
2. Run `make verify PROVE=1`. The loop requires a clean pass before it creates a separate copy for each fault. A command failure must show the expected assertion.
3. Use `python3 script/verify-runtime.py --leg scored-run` or `--leg gateway-isolation` to diagnose a single leg. Use `--leg faults` for all fault assertions or `--fault NAME` for one. These commands do not establish a full pass.
4. For `dungeness run-package` and interactive `/evaluate`, run `python3 script/check-package-interactive-eval.py --tools /path/to/openrsi-problems [--gateway-image <sha256:…>]` (or `make check-package-eval TOOLS_DIR=/path/to/openrsi-problems [VERIFY_GATEWAY_IMAGE=<sha256:…>]`). Prerequisites: local Docker daemon and a local `openrsi-problems` checkout containing `script/problem_check.py` (default `../openrsi-problems`). Pass `--gateway-image` to stay offline; without it, the script builds `services/gateway` via Docker. It runs four zero-paid-LLM Docker checks (interactive isolation + `/evaluate` refund/invalid/score + independent final grading + zero leaked containers/networks, Rule 6 `final_scorer_env` refusal in interactive mode, Rule 5 `evaluator.research` refusal, and non-interactive `final_scorer_env` isolation) and removes its temporary tags on exit. This check is not wired into `.github/workflows/check.yml` because CI does not check out `openrsi-problems`.

The scored run writes a candidate from the local Anthropic Messages response. The stock adapter retries one settled 429. The gateway rejects the next request after the synthetic charge exhausts the run budget. The offline verifier records score 42 for the expected candidate. The evidence records both gateway and provider counts.

The run file check copies an offline fixture, truncates the execution result and usage summary, appends a torn event, and adds a stray record. Finalization must record failure and publish the intact evaluator score. Resume must recover the candidate and score history. The `fragile-run-reader` fault restores the strict execution result read and must fail with `VERIFY: finalization raised on damaged run files`. This check starts no containers.

The same check interrupts finalization while reading the execution outcome and verifies that the interruption propagates after a failed status is saved. The `unguarded-finalization` fault skips that write and must fail at the interrupted run's terminal status assertion.

# Evidence

Read `.verify/evidence.json` for the latest `make verify` invocation. Read `.verify/verify/evidence.json` and `.verify/prove/evidence.json` for complete loop results. The corresponding directories hold redacted command logs. Compare the commit, image and fixture hashes, test counts, usage state, and fault assertions.

# Cleanup

The loop removes its scratch copies and Docker resources after each run. Evidence records the checked Harbor projects and the image IDs removed under each fixture owner. If Docker teardown fails, use those names and labels to establish ownership before removing any remaining resources.

# Gotchas

- The host-bridge isolation leg and fault require Linux x86-64. Docker on macOS puts that bridge inside a Linux VM.
- Colima VirtioFS can map the bind owner to a different UID and GID. The unmodified gateway then fails to change permissions on its usage directory. The scored fixture uses Docker's reported owner and records the override as `patched`. The scored leg can pass on its own. Both full modes record a failure whenever the override is used.
- Image preflight requires a preloaded local image. The verification loop makes zero paid model calls.
- A fixture score and simulated charges establish local behavior. Live entitlements, provider billing, signed Mac execution, and official verifier receipts require separate runs.
- The runner rewrites provider destinations in the scratch fixture. The score applies to that fixture route. Adjacent consumers and their deployed pins require their own loops.
- A Docker engine that grants another UID access to private bind-mounted files fails the gateway isolation leg. Use a compatible local engine for a full pass.
- The scored fixture uses the offline launcher. It does not run the default online launch through `uvx`.
- The loop starts the CLI with `python dungeness` in the locked environment. This bypasses the CLI shebang.
- The scored fixture removes the full-benchmark evaluation stanza. The evaluation sidecar stays off.
- The gateway image uses preloaded dependencies. The loop does not run the production image's `pip install`.
- The scored CLI and Harbor run sends only non-streaming Anthropic Messages requests to the HTTP mock. The Docker gateway isolation check uses an HTTP mock for nine non-Bedrock routes. Route discovery checks all eleven registered routes, including `amazon-bedrock-claude`, `amazon-bedrock-runtime`, and `typesafe`. Gateway unit tests mock the upstream for each Bedrock route.
- After an intentional registry change, update `ROUTES` and `EXPECTED_POLICY_SHA256` in `script/verify-runtime.py`. Get the route IDs and digest from `dungeness providers --details`.
- GitHub Actions skips the runtime verification job until `RUNTIME_VERIFY_CACHE_KEY` is set and fails the restore if the cache is missing. GitHub evicts caches that go unused for seven days. A maintainer must recreate an evicted cache from the default branch.
- GitHub Actions does not run `script/check-package-interactive-eval.py` because `.github/workflows/check.yml` does not check out `openrsi-problems`. Run it locally when modifying `src/dungeness/package/` or `services/gateway/gateway_evaluator.py`, and report it as skipped when no `openrsi-problems` checkout is available.
- On macOS, `PROVE=1` stops before seeding faults while gateway isolation fails. Use `--leg faults` to diagnose the seeded assertions.
