# Gateway spend and isolation

The gateway enforces per-run request, token, and USD limits, stops inference after ambiguous/interrupted accounting, strips and redacts private credentials from harness traffic and artifacts, and isolates containers on internal Docker bridges.

## Sub-features

- `spend-budget-cutoff` settles usage in `usage/summary.json` and rejects further calls once the run budget is exhausted.
- `spend-cut-stream-latch` marks accounting `incomplete` on an interrupted stream and blocks any subsequent replay (`model_accounting_incomplete`).
- `isolation-credential-boundary` mounts credentials read-only (`0600`) only in the gateway, keeps secrets out of Docker env/logs/artifacts, and redacts literal credential echoes.
- `isolation-network-hardening` enforces read-only root, dropped Linux capabilities, `no-new-privileges`, disabled `/web/search` and `/web/fetch` (`410`), and isolated internal bridges with no host or cross-run reachability.
- `run-file-recovery` records terminal failure status and preserves intact evaluator scores when execution or usage files are damaged or finalization is interrupted.

## How to get to it (user POV)

- Run a standard compiled run with `python dungeness run <run-spec.yaml> --namespace <ns> --run-id <id>`.
- Inspect gateway health and remaining budget from inside a run via `GET http://gateway:8080/healthz` and `GET http://gateway:8080/status`.
- Inspect settled usage and event history in `<run-dir>/usage/summary.json`, `<run-dir>/usage/events.jsonl`, and `<run-dir>/record.json`.

## Driving it with verify-runtime

Preconditions:

- Local Docker engine and Python 3.12 `uv` environment are available.
- For full `verify-runtime.py` legs, `DUNGENESS_VERIFY_UV_CACHE`, `DUNGENESS_VERIFY_IMAGE`, and `DUNGENESS_VERIFY_STOCK_ADAPTER` are set and `python3 script/verify-runtime.py --doctor` prints `READY`.

- **Offline unit and fault-seed checks.** Run `make check`. Every suite (`tests`, `services/gateway/tests`, `tools/transcripts`, `Harbor adapter contract`) exits `0`, including validation that every fault in `script/verify-runtime.py` mutates its real source file.
- **Private bind mount startup.** Run `python3 script/verify-runtime.py --fault chmod-private-usage-mount`. The offline permissions test catches an unnecessary mode change on a private mount whose reported owner cannot change that mode.
- **Gateway hardening and cut-stream probe.** Run `python3 script/check-gateway-isolation.py` (or `python3 script/verify-runtime.py --leg gateway-isolation` offline). Stdout prints `PASS: Nine synthetic routes, including Jev with ChatGPT, and interrupted-stream accounting...`, confirming credential redaction, `0700`/`0600` usage permissions, denied untrusted UID reads, `410` on `/web/*`, `incomplete` state on cut stream, and `model_accounting_incomplete` on replay.
- **Scored Harbor budget cutoff and leak scan.** Run `python3 script/verify-runtime.py --leg scored-run`. The offline Anthropic fixture settles at 2 upstream requests, 1 `model_budget_exhausted` rejection, score `42`, zero canary leaks in output/artifacts, and clean container/image/staging teardown in `.verify/scored-run/evidence.json`.
- **Two-run host and cross-run isolation (Linux x86-64).** Run `make check-run-isolation`. Stdout prints `PASS: two simultaneous generated run topologies; no paid inference`, proving own gateway/problem/scorer access works while host listeners, other runs, direct scorer/provider access, private mounts, and raw sockets are blocked.
- **Seeded-fault proof.** Run `make verify PROVE=1` (writes `.verify/prove/evidence.json`) or a single fault with `python3 script/verify-runtime.py --fault replay-after-cut` (writes `.verify/<fault>/evidence.json`). Each fault fails at its expected assertion with zero cleanup errors.

## Gotchas

- `make check-run-isolation` and the `failed-run-boundary` fault require Linux x86-64; on macOS, Docker's bridge lives inside a Linux VM so that leg is skipped and must be reported as skipped.
- On Colima VirtioFS, bind-mount UID/GID remapping triggers a `patched` override in `scored-run`; the standalone leg can pass, but full `make verify` and `PROVE=1` fail intentionally when `patched` is set.
- Do not rely on `script/check-gateway-isolation.py` without `--image` when offline; without `--image` it runs `docker build` against `services/gateway`.
