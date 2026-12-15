# Evaluator gateway

The gateway mediates harness access to a stateless per-run evaluator sidecar on `problem_internal`, enforcing payload size limits, submission caps, FIFO concurrency queueing, malformed-input refunds, and canonical event logging without exposing `usage/`, `.event-token`, or credentials to the evaluator.

## Sub-features

- `evaluator-status` serves `GET /evaluator/status` with `submissions_used`, `submissions_limit`, `submissions_remaining`, `best_score`, and `max_parallel_evaluations`.
- `evaluator-score` forwards bounded opaque candidate bytes on `POST /evaluator/score` (stripping caller `Authorization` headers), updates `best_score` and submission counters, and retains passing-candidate snapshots in `0700`/`0600` usage storage.
- `evaluator-refund-and-caps` refunds reserved submissions on malformed payloads (`400`) and rejects requests once `submissions_limit` is reached (`budget_rejected`).
- `evaluator-boundary` isolates `dev-scorer` on `problem_internal` without `/var/lib/testbed/usage` mounts and rejects unauthenticated `POST /internal/events` calls with `403`.
- `evaluator-history-cli` displays canonical `evaluation.completed` scores and supplemental `metrics` via `dungeness evals`.

## How to get to it (user POV)

- From inside a harness container, query `GET http://gateway:8080/evaluator/status` and submit candidates to `POST http://gateway:8080/evaluator/score` (or use `python /run/openrsi/evaluate` in package runs).
- From the host CLI, inspect recorded evaluations with `python dungeness evals <run-id-or-path> [--jsonl]`.

## Driving it with check-run-isolation and gateway tests

Preconditions:

- Python 3.12 `uv` environment with `--group gateway` is available.
- For real-Docker sidecar verification, local Linux x86-64 Docker + Docker Compose is available (or local Docker + `openrsi-problems` for the package bridge path).

- **Offline evaluator gateway and CLI unit suites.** Run `PYTHONPATH=src:services/gateway uv run --locked --group gateway python -m unittest discover -s services/gateway/tests -p test_evaluator_gateway.py` and `PYTHONPATH=src:services/gateway uv run --locked --group gateway python -m unittest discover -s tests -p 'test_*eval*.py'` (also included in `make check`). All suites exit `0`, covering `/evaluator/status`, `/evaluator/score`, header stripping, submission caps, refunds, queueing, and `dungeness evals` formatting.
- **Two-run Compose evaluator isolation (Linux x86-64).** Run `make check-run-isolation`. Each run's `main` container asserts `GET http://gateway:8080/evaluator/status` returns `submissions_limit=10, submissions_used=0`, `POST http://gateway:8080/evaluator/score` strips `Authorization` and returns `score=42, submissions_remaining=9`, `POST http://gateway:8080/internal/events` returns `403`, direct `dev-scorer:8090` access fails, and `dev-scorer` has no `/var/lib/testbed/usage` mount.
- **Interactive package evaluator bridge (macOS or Linux Docker).** Run `python3 script/check-package-interactive-eval.py --tools /path/to/openrsi-problems [--gateway-image sha256:…]`. Confirms `400` refund, `invalid` detail, `ok` score `500`, and strictly ordered `usage/events.jsonl` entries.

## Gotchas

- `make verify`'s `scored-run` leg disables the full-benchmark evaluation sidecar, so `scored-run` does not exercise `/evaluator/*`.
- `make check-run-isolation` requires Linux x86-64; on macOS, use `script/check-package-interactive-eval.py` (with `openrsi-problems`) plus the offline unit tests, and explicitly report `run-isolation` as skipped. Note that on Colima VirtioFS the gateway container can fail to `chmod` the bind-mounted `/usage` directory, requiring Linux x86-64 for the real-Docker probe.
- `script/verify-runtime.py` does not currently seed a fault in `services/gateway/gateway_evaluator.py`.
