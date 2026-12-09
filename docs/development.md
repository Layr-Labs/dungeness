# Development

Use uv and Python 3.11 or 3.12 for the core/gateway checks. The root
`pyproject.toml` and `uv.lock` define reproducible development dependencies.
Run all offline checks from the repository root with `make check`, which runs
`make check-core` and `make check-harbor`. The core command runs:

```sh
uv run --locked --group gateway python script/check.py
```

`script/check.py` runs the `tests`, `services/gateway/tests` and
`tools/transcripts` suites in separate interpreters (up to 4 parallel workers by
default; override with `--jobs N` or `DUNGENESS_CHECK_JOBS`, or `1` for serial
discovery). It does not start Docker or call model providers. It also verifies
that `services/gateway/requirements.txt` matches the pinned dependencies in
`pyproject.toml`; update both and regenerate `uv.lock` when changing gateway
dependencies.

The core suite skips Harbor adapter tests when Harbor is absent. Run them
separately on Python 3.12:

```sh
uv run --isolated --locked --python 3.12 --group harbor python script/check.py --harbor-only
```

Gateway and Harbor dependency groups are mutually exclusive because the pinned
Harbor requires a different Uvicorn version than the gateway; they also run in
separate environments in production. `--harbor-only` fails if Harbor is
unavailable rather than silently skipping. CI runs both commands.

When `UV_OFFLINE=1` is set and the checkout contains `uv.lock`, `dungeness run`
launches Harbor with the locked `harbor` dependency group. With network access
and `UV_OFFLINE` unset, warm the cache once from the repository root using the
Python version and cache directory for the offline run:

```sh
uv run --isolated --locked --python 3.12 --group harbor harbor --version
```

An earlier online run through `uvx` can leave different dependency versions in
the cache. This warms the cache without changing the checkout's `.venv`. Because
the CLI's shebang resolves script dependencies using package index metadata that
may be absent offline, start offline runs with the project lock:

```sh
UV_OFFLINE=1 uv run --isolated --locked --python 3.12 python dungeness run …
```

This is currently a source-checkout runtime. The project manifest does not
provide a wheel or console entrypoint: installed assets and workspace paths must
be separated before claiming that packaging contract.

## Component ownership

- `src/dungeness/execution/harbor.py`: Harbor job/task rendering, pinned launch
  command, control-plane environment preparation, trusted-adapter validation and
  result interpretation. Accepts validated inputs and explicit paths; importing
  it does not load the compiler, gateway or Harbor SDK. The SDK-dependent
  `CommandAgent` stays at `adapters/harbor/command_agent.py` to preserve the
  job's trusted import path; the compiler and CLI retain compatibility imports.
- `src/dungeness/execution/runner.py`: Run orchestration (rendering, launch,
  outcome handling, record finalization and render retention/disposal). Takes
  explicit paths, a renderer command and retention settings; receives record
  persistence through two typed callbacks so it does not import the CLI or own
  the record schema.
- `src/dungeness/records.py`: Atomic JSON persistence, Git provenance and
  run-record initialization/finalization, including read-only historical
  evidence compatibility. Receives an explicit storage root, launcher metadata
  and an execution-result interpreter; imports neither execution nor the
  compiler/gateway. The CLI supplies the Harbor interpreter and retains its
  existing helper entry points.
- `src/dungeness/execution/environments.py`: Run-scoped Docker discovery and
  teardown, shared with `dungeness clean`.
- `src/dungeness/execution/process.py`: Subprocess output streaming and
  interrupted-child reaping before teardown. Children stay in the caller's
  process group so OpenRSI's group cancellation reaches them. Termination allows
  a 10-second grace period before killing an unresponsive child. Cleanup
  attempts all stages even when record finalization fails, and secondary errors
  do not replace the original execution failure or cancellation.
- `dungeness`, `src/dungeness/compiler.py`, `services/gateway/`: Configuration
  resolution, record lookup and standalone verification live in the root CLI;
  task validation and generic compilation in the compiler; model policy,
  mediated evaluation and accounting in the gateway.
- `src/dungeness/scaffolds.py`: Materializes schema-v2 scaffold manifests using
  explicit file mappings and text edits with expected match counts, with no
  language filenames or problem-specific validation stages. OpenRSI's problem
  sources, scaffolds and verifier bundles live in
  [openrsi-problems](https://github.com/Layr-Labs/openrsi-problems/tree/main/problems);
  the platform installs the selected signed package into the disposable runtime.
  Candidate files and trusted edits remain separate; submitted harnesses cannot
  choose the manifest or load preparation code. See [trusted scaffolds](scaffolds.md).
- `src/dungeness/credential_access.py` and `src/dungeness/execution/credentials.py`:
  The trusted launcher's explicit credential preparation API and its adapter for
  compiled Compose metadata and env-file precedence. Neither performs login,
  refresh or account discovery. `services/gateway/model_access.py` loads access
  routes and authentication recipes from `services/gateway/model-access.json`
  for the gateway. See [integration](integrating-model-access.md) before adding
  an access route.

## Making changes

1. Identify the owner of the behavior using the component boundaries above.
2. Add a focused regression for a changed execution or security contract.
3. Update the canonical guide and [migration notes](migration.md) if callers must adapt.
4. Run the applicable offline, container and consumer checks.
5. Treat consumer runtime pins and deployments as separate, qualified updates.

Keep CLI commands, record collection paths, schemas and execution behavior
stable during module extraction. Configuration and record modules must not start
services or import container orchestration. Compilation produces an execution
plan; the execution adapter owns launching and cleanup. The gateway owns model
policy and accounting. Problem preparation and grading belong to trusted problem
implementations. Submitted harnesses must never select Python modules imported
on the host.

Preserve behavioral tests when moving code. Where a feature is deliberately
retired, test explicit rejection rather than silently ignoring old settings.
Update exports, documentation links and OpenRSI consumer tests with each
affected boundary. Changes to model credentials, accounting, isolation or
candidate verification need their own focused validation.

Compiler and record tests use a disposable runtime populated from synthetic
records under `tests/fixtures/runtime/`. Gateway tests use synthetic providers
under `.invalid` domains to check routing, authentication, expiry and usage
accounting without provider accounts or live inference. Challenge grader tests
live with the OpenRSI problem assets. No Dungeness check requires an OpenRSI
checkout.

Resume provenance hashes the copied candidate in the rendered workspace. Single
files retain SHA-256 of raw bytes. Directory hashes use SHA-256 of
`dungeness-resume-directory-v1\n` followed by compact ASCII JSON. Entries are
sorted by relative path components and contain `[path, "directory"]` or
`[path, "file", content_sha256, executable_boolean]`; the root itself is
omitted. This records empty directories and executable flags without depending
on host paths, timestamps, or ambiguous concatenations of names and contents.

## Integration checks

These checks require Docker and do not use paid accounts. Test-only upstreams
belong in a synthetic trusted registry, never in a production endpoint override:

- `python3 script/check-gateway-isolation.py`: Exercises the gateway with
  synthetic credentials and mock inference.
- `make check-run-isolation`: Runs `script/check-run-isolation.py --ipv6` (set
  `VERIFY_GATEWAY_IMAGE` to test a specific image) with two simultaneous runs
  and synthetic credentials. Run this for network-policy changes; see
  [per-run isolation](network-isolation.md).
- `make verify` (or `PROVE=1 make verify`): Runs `script/verify-runtime.py`
  (supports `--prove`, `--doctor`, `--leg {scored-run,gateway-isolation,faults}`
  and `--fault`), the offline runtime verification and fault-injection loop.

Before updating a platform's pin, run its real compiler contract tests against a
clean candidate commit and exercise its execution adapter with a synthetic
provider. See [runtime compatibility](runtime-contract.md#verification). Record
what was tested: offline compatibility, Docker execution and deployed service
qualification are distinct results.
