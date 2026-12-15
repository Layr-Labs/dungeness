# Dungeness verification map

This directory is the maintained source for verifying the user-facing behavior of Dungeness. Read this index before driving the runtime, then use the matching feature file as the recipe.

## Baseline preconditions

- Work from a clean repository checkout for full loop runs (`make verify` and `make verify PROVE=1`).
- Use Python 3.12 with `uv` and a local Docker engine with Docker Compose on `PATH`.
- For offline full-loop runs, set `DUNGENESS_VERIFY_UV_CACHE`, `DUNGENESS_VERIFY_IMAGE` (full `sha256:…` ID matching host architecture and `services/gateway/requirements.txt`), and `DUNGENESS_VERIFY_STOCK_ADAPTER` (pinned SHA-256).
- Run `python3 script/verify-runtime.py --doctor` and require a `READY` result before trusting full-loop runs.
- For package-runner real-Docker checks, provide a local `openrsi-problems` checkout containing `script/problem_check.py`.

## Driving conventions

- Run `make check` first for fast offline unit, gateway, transcript, Harbor adapter, and seeded-fault integrity checks.
- Run the offline verification loop through `make verify` or `python3 script/verify-runtime.py --leg <leg>` / `--fault <name>`.
- Run standalone Docker probes (`script/check-gateway-isolation.py`, `script/check-run-isolation.py`, `script/check-package-interactive-eval.py`) only with synthetic credentials and local fixtures—never live paid keys.
- Treat every command as literal and keep quoted flags unchanged.
- Do not delete `.verify/` evidence directories during cleanup.

## Proof and skip reporting

- Full-loop proof records commit SHA, fixture/image/lock digests, tool versions, test counts, usage state, and cleanup status in `.verify/evidence.json` (plus `.verify/<mode>/evidence.json` and redacted command logs).
- Standalone Docker probes report explicit success lines (`PASS:` for isolation probes, `>> ALL 4 real-Docker E2E checks PASSED!` for `check-package-interactive-eval.py`) and exit code `0`; keep stdout/stderr transcripts alongside the command run.
- Report any skipped platform or prerequisite leg (for example, Linux x86-64 `run-isolation` on macOS, or missing `openrsi-problems` checkout for package E2E) with the exact unmet precondition.
- Never claim a skipped entry point was verified through unit tests or another leg.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order.

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with <harness>` starts with `Preconditions:` and uses labeled bullets that pair each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

- [Gateway spend and isolation](./gateway-spend-isolation.md) covers budget enforcement, interrupted-stream latching, credential non-disclosure, container/network isolation, and run-file recovery.
- [Package runner and interactive evaluation](./package-runner.md) covers `dungeness run-package` spec validation, isolated container execution, live `/evaluate` round-trips, and independent final grading.
- [Evaluator gateway](./evaluator-gateway.md) covers gateway-mediated `/evaluator/status` and `/evaluator/score`, submission caps, refunds, canonical event ordering, and `dungeness evals`.
- [Local subscriptions and access routes](./local-subscriptions.md) covers `dungeness providers --details`, `openai-chatgpt` and `claude-subscription` credential staging, expiry enforcement, and no-fallback routing.
