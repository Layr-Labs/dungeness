---
name: gateway-restarts-keep-spend-ledger
description: Check that gateway restarts keep spend limits and prior debits after changes to request admission, reservations, or how the gateway saves or loads spending records.
---

# Gateway restarts keep the spend ledger

A replacement gateway for the same run should keep prior debits and credits reserved for active requests. It should preserve the latch, the incomplete-accounting flag that blocks new requests.

A gateway that forgets this information can spend past the run's limit or reuse credits tied up in earlier calls.

`src/dungeness/compiler.py:1489–1541` sets no Docker `restart` policy for the gateway, so the four failures can occur when an operator restarts it or if a future restart policy replaces it.

TLC explores the order of admission, settlement, and replacement in [GatewayRestartsKeepSpendLedger.tla](GatewayRestartsKeepSpendLedger.tla). [check.py](check.py) checks the source shapes and replays the failures against the real ledger.

## Run the check

Use Python 3.12, an existing JDK, and TLC 1.7.4. The checker tries executable Java from `JAVA_HOME`, Homebrew OpenJDK, then `PATH`. It reads the jar from `TLA2TOOLS_JAR` or `~/.local/share/tlaplus/tla2tools-1.7.4.jar` and requires SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`.

From the repository root:

```sh
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --facts
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --repro
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --prove
```

Use `--only restart`, `--only scoped`, or `--only fix` for one configuration. Use `--out DIR` to keep generated configs and logs in scratch; otherwise they are deleted on exit. The checker runs separately from `make verify`.

- The default run exits `1` at the sync commit because it finds four known restart failures. It exits `0` if all selected rules hold.
- `--prove` is the self-check. It exits `0` when it reproduces the known restart failures, confirms both passing configurations, and catches the seeded failure. It exits `1` when those results differ.
- `--facts` and `--repro` exit `0` when the source checks and requested replay pass. A replay assertion failure exits `1`.
- Exit `2` means the check could not finish. Read the setup error, `DRIFT`, `OUT OF SYNC`, or `VACUOUS` message.

Run `--prove --out DIR`, then use /statechart on the copied spec with each generated config. The reach configs are expected to break their negated witnesses. Check each shortest failure path against the source actions and `--repro`. If a path requires a step the code cannot take, correct the model and its coverage entry.

## Code the check reads

Sync commit `4588e59cdbb975361eee13767eecdcfeab1450f3`. Both covered files are under `services/gateway/`.

| File and source | Model action or observed fact |
| --- | --- |
| `gateway_runtime.py:171–175`, `Gateway.__init__` | Constructs a new `UsageLedger` with the run ID and usage directory from the environment. |
| `gateway_usage.py:262–333`, `UsageLedger.__init__`, snapshot and summary methods | `ReloadsLedger=FALSE`. The constructor zeros normalized spend, budget spend, and the request count, clears both reservation maps and the latch, and replaces `summary.json`. |
| `gateway_runtime.py:256–268`, `Gateway.admit_model` | Allowlisted traffic uses `UsageLedger.admit_model`. Bounded sizing and admission share its lock. |
| `gateway_usage.py:496–568`, `reserve`, `available_model_usd`, `admit_model` | `AdmissionChecksIncomplete=TRUE` and `ReserveChecksIncomplete=TRUE`. Admission subtracts the greater of normalized and budget spend plus all active USD reservations. |
| `gateway_usage.py:600–626` and `gateway_runtime.py:385–391` | `WriteUsage` calls `add_model_usage` to add a debit and replace the summary. Missing budget cost sets the latch at this step. |
| `gateway_usage.py:54–86, 410–452, 628–644` and `gateway_runtime.py:463–489` | `AppendAccounting` calls `record` to append `model.accounting` with a `budget_usd` field to `events.jsonl` after the summary write. The modeled path does not use `usage.json`. |
| `gateway_usage.py:570–576` and `gateway_runtime.py:514` | `ReleaseReservation` calls `finish_model` to release the hold. A missing usage receipt can first set the latch here. |

The checker compares covered definitions to their pinned ASTs, ignoring comments and docstrings. It accepts both latch checks in place or their exact deletion for the scratch mutation. Removing only one gives `OUT OF SYNC`, even with `--allow-drift`. Both must be removed to seed an admission failure because `admit_model` calls `reserve`.

## Cases the model checks

| Configuration | Behavior | TLC 1.7.4 at the sync commit |
| --- | --- | --- |
| `restart` | Current constructor with up to one replacement on the same directory. Runs each rule separately to get its shortest trace. | Breaks all four rules. See What goes wrong after a restart. |
| `scoped` | Current ledger with one process and no replacement. | All four rules hold over 123 generated and 84 distinct states, depth 9. Reaches 4/4 guard states. |
| `fix` | Proposed recovery with up to one replacement. Reads prior summary and accounting events before publishing the new summary. | All four rules and `RecoveredAccountingMatchesRun` hold over 515 generated and 291 distinct states, depth 10. Reaches 8/8 guard states. |

The model covers one run, a cap of two integer dollar units, up to three admissions per process (up to six with replacement), and a gateway concurrency limit of two one-unit reservations. A valid response debits one unit in each of the normalized and budget counters. A missing receipt or missing budget cost adds zero units and latches accounting at the corresponding write. Thus a positive charge fits its own reservation. The ledger retains a reservation after the charge until `finish_model` releases it.

Each transition is a completed ledger call, construction, or intentional idle. On a single gateway event loop, the finalizer does not yield between writing usage, appending accounting, and releasing the hold. Replacement may cut between those steps, but no other admission or settlement can interleave there. The old process stops and completed writes survive. An idle gateway can stutter only when it has no current work or replacements left and admissions are blocked; deadlock checking stays on.

The fix model restores spend from the larger of the summary and the event total. The summary already includes debits that have no event yet. Recovery from a stale or missing summary is outside the model. The fix keeps saved reservations held when the old process cannot settle them. The current summary reports only `pending` and cannot identify or size those holds. Recovery needs exact holds in the accounting snapshot or a journal. The fix checks restored spend and the recorded latch directly, even when another admission guard would block a request.

If the old process dies after detecting a missing receipt and before `finish_model` records it, the restored hold stays pending. The model preserves a latch that the old process already set. The bounds exclude accounted zero-cost requests, positive debits with missing receipts, unequal normalized and budget charges, and charges above a reservation. They also exclude legacy and exclusive admission, request ID reuse, token accounting, exceptions midway through settlement, power loss and partial writes, overlapping gateways, and reconciliation of recovered holds.

Both passing configurations must reach concurrent reservations, a fully journaled cap, and both ways to latch incomplete accounting. The fix must also reach replacement with a journaled debit, a debit present only in the summary, an outstanding reservation, and a latched ledger. After the rules pass, each guard runs separately. Any missing witness produces `VACUOUS` and exit `2`.

## What goes wrong after a restart

| Rule | `restart` TLC run | Shortest path in the gateway |
| --- | --- | --- |
| `BudgetRespectsPriorDebits` | 794 generated, 763 distinct, 9 steps | Fill the run's cap, replace the gateway, then admit and debit one more call. |
| `IncompleteLatchSurvivesRestart` | 49 generated, 49 distinct, 4 steps | Admit a call, hit missing budget cost in `add_model_usage`, replace the gateway, and admit another call. |
| `SummaryMatchesCumulativeEvents` | 42 generated, 42 distinct, 4 steps | Admit a call, write its debit, append its accounting event, and replace the gateway. The replacement summary shows zero. |
| `InFlightReservationsSurviveRestart` | 8 generated, 8 distinct, 2 steps | Admit a call and replace the gateway while that call still holds its reservation. |

`--repro` calls the real ledger methods directly, without provider traffic. It records $2 against a $2 cap and checks that the ledger rejects the next admission. Construction on the same directory rewrites both spend counters to zero with the accounting events unchanged. Another request settles for cumulative debits of $3. That can also happen if the second debit was written to the summary but not yet journaled. In separate runs, both incomplete-accounting paths block admission until reconstruction. Reconstruction also clears one or two active reservations and admits a new request.

`--prove` requires the real ledger findings, every restart counterexample, and both passing configurations with their reach guards. It removes both incomplete checks from a scratch copy. The mutated ledger must admit a request after setting the latch. TLC must report the same failure in `scoped` without a replacement. With `AdmissionChecksIncomplete=FALSE` and `ReserveChecksIncomplete=FALSE`, `scoped` breaks `IncompleteLatchSurvivesRestart` after 35 generated and 31 distinct states, in 5 steps.

## Update the check

1. Read any covered change that triggers `DRIFT` and map it to the affected model action and its source entry.
2. Update the AST recognizer, model, and replay for an intended accounting change. Use `--allow-drift` only after reading the source diff.
3. Run the modes above and read the results with /statechart. Update the seed if the recognized admission guards change.
4. Move the sync commit only after checking the match between code and model. Use /maintain-formal-verification-skill to refresh stale coverage.
