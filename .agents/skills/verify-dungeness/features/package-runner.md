# Package runner and interactive evaluation

`dungeness run-package` executes an `openrsi-problem-v1` package spec in isolated Docker containers, optionally exposes an interactive `/evaluate` endpoint to the harness via a stateless file-RPC bridge, and runs independent final grading on a frozen candidate snapshot.

## Sub-features

- `package-validate` verifies spec schema, pinned `source_sha256` and `tools_sha256`, host resource capacity without clamping, and policy rules before starting containers.
- `package-isolation` runs the harness on `--internal agent_internal` without Docker socket, internet egress, direct `dev-scorer:8090` access, or `final_scorer_env` secrets.
- `package-interactive-evaluate` routes harness `/run/openrsi/evaluate` calls through `gateway_evaluator.py` and the `problem_internal` bridge to the host `HostEvalDispatcher`, refunding malformed submissions and recording all events in one ordered `usage/events.jsonl`.
- `package-policy-refusals` refuses interactive mode when `final_scorer_env` is non-empty (Rule 6) or when the problem declares `evaluator.research` (Rule 5).
- `package-final-grading` grades the frozen final workspace independently (injecting `final_scorer_env` only into the non-interactive final scorer) and tears down all `dungeness-pkg-*` containers and networks.

## How to get to it (user POV)

- Validate a package spec offline with `python dungeness run-package <spec.json> --validate-only [--skip-image-check]`.
- Execute a package run with `python dungeness run-package <spec.json>`.
- Inside an interactive-evaluation harness container, query status with `python /run/openrsi/evaluate --status` or submit a candidate with `python /run/openrsi/evaluate --json`.
- Read the final result in `<output>/record.json` and canonical event history in `<output>/usage/events.jsonl`.

## Driving it with check-package-interactive-eval

Preconditions:

- Local Docker daemon is running.
- A local checkout of `openrsi-problems` containing `script/problem_check.py` is available (default `../openrsi-problems`, or passed via `--tools` / `TOOLS_DIR`).
- For offline execution without building `services/gateway` from PyPI, pass a prebuilt gateway image ID via `--gateway-image sha256:…` (or `VERIFY_GATEWAY_IMAGE=sha256:…`).

- **Offline unit coverage.** Run `PYTHONPATH=src:services/gateway uv run --locked --group gateway python -m unittest discover -s tests -p 'test_package_*.py'` (also included in `make check`). Both modules (`test_package_runner.py` and `test_package_interactive_eval.py`) exit `0`, exercising spec validation, candidate capture, engine cancellation, and bridge contracts without Docker.
- **Full real-Docker 4-check E2E probe.** Run `python3 script/check-package-interactive-eval.py --tools /path/to/openrsi-problems` (or `make check-package-eval TOOLS_DIR=/path/to/openrsi-problems [VERIFY_GATEWAY_IMAGE=sha256:…]`). Stdout prints:
  - `[1/4]` interactive run: harness verifies no Docker socket, no `HELD_OUT_BONUS`, blocked `dev-scorer:8090` and `1.1.1.1:80`, `/run/openrsi/evaluate --status` (`submissions_limit=5`), corrupt tar `400` refund (`submissions_used=0`), invalid candidate detail, valid score `500`, and final independent grading overriding to score `250`, with `evaluation.refunded` + `evaluation.completed` in sequence order in `usage/events.jsonl` and zero leaked `dungeness-pkg-*` containers/networks.
  - `[2/4]` rejects an interactive spec that sets `final_scorer_env` (`ValueError` mentioning `final_scorer_env`).
  - `[3/4]` rejects an interactive spec that sets `evaluator.research` (`ValueError` mentioning `evaluator.research`).
  - `[4/4]` non-interactive `final_scorer_env` isolation: final scorer receives `HELD_OUT_BONUS=10` and yields score `260` while build stage and harness never see the secret.
  - Final line: `>> ALL 4 real-Docker E2E checks PASSED!` with exit code `0`.

## Gotchas

- `.github/workflows/check.yml` does not check out `openrsi-problems`, so `script/check-package-interactive-eval.py` is not run in CI yet; run it locally whenever changing `src/dungeness/package/` or `services/gateway/gateway_evaluator.py`, and report it as skipped if no `openrsi-problems` checkout is available.
- On macOS with Colima VirtioFS, the gateway container can exit `1` if it cannot `chmod` the bind-mounted `/usage` directory; treat that engine limitation as an environment blocker and verify on Linux x86-64.
- Without `--gateway-image`, the script builds `services/gateway` using network access and removes the temporary tags in its `finally` block.
- `script/verify-runtime.py` does not currently include a seeded fault targeting `src/dungeness/package/`; do not treat `make verify PROVE=1` alone as proof of `run-package`.
