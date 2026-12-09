# Repository maintenance

| Script | Purpose |
| --- | --- |
| `check.py` | Offline core, gateway and transcript suites; run through `make check`. |
| `export_runtime.py` | Export committed, allowlisted runtime files; see [runtime distribution](../docs/runtime-distribution.md). |
| `check-gateway-isolation.py` | Docker check of gateway credentials, redaction, mounts and hardening. |
| `check-run-isolation.py` | Two simultaneous run topologies, host/other-run denial and own-run operation; run through `make check-run-isolation`. |
| `check-google-client.py` | The pinned Google SDK against a local gateway and synthetic upstream. |
| `verify-runtime.py`, `verify/` | End-to-end offline verification loop; run through `make verify` (`PROVE=1` adds fault assertions). |

None of these uses paid model access. See [development](../docs/development.md).
