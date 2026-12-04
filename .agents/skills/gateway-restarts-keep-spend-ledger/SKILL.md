---
name: gateway-restarts-keep-spend-ledger
description: Check that gateway restarts keep spend limits and prior debits after changes to request admission, reservations, or how the gateway saves or loads spending records.
---

# Gateway restarts keep the spend ledger

A replacement gateway for the same run keeps prior debits and the credits reserved for active requests. It also keeps the latch, the incomplete-accounting flag that blocks new requests, and sets it when it recovers a reservation. The call behind a recovered reservation was cut before its usage receipt or before its release, so its cost is treated as unknown.

A gateway that forgets this information can spend past the run's limit or reuse credits tied up in earlier calls. The ledger reloads its saved summary and event log on construction, and this check fails if that stops being true.

`src/dungeness/compiler.py:1489–1541` sets no Docker `restart` policy for the gateway, so a replacement happens when an operator restarts it or if a future restart policy is added.

TLC explores the order of admission, settlement, and replacement in [GatewayRestartsKeepSpendLedger.tla](GatewayRestartsKeepSpendLedger.tla). [check.py](check.py) checks the source shapes and replays the restart cases against the real ledger.

## Run the check

Use Python 3.12, an existing JDK, and TLC 1.7.4. The checker tries executable Java from `JAVA_HOME`, Homebrew OpenJDK, then `PATH`. It reads the jar from `TLA2TOOLS_JAR` or `~/.local/share/tlaplus/tla2tools-1.7.4.jar` and requires SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`.

From the repository root:

```sh
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --facts
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --repro
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py
python3.12 .agents/skills/gateway-restarts-keep-spend-ledger/check.py --prove
```

Use `--only scoped`, `--only restart`, or `--only request-limit` for one configuration. Use `--out DIR` to keep generated configs and logs in scratch; otherwise they are deleted on exit. The checker runs separately from `make verify`.

- The default run exits `0` when every rule holds in all three configurations and every guard state is reached. It exits `1` when TLC breaks a rule.
- `--prove` is the self-check. It exits `0` when the current code passes the replay and all three configurations, the check catches both deliberate breaks, and the source checks refuse six edits. It exits `1` when those results differ.
- `--facts` and `--repro` exit `0` when the source checks and requested replay pass. A replay assertion failure exits `1`.
- Exit `2` means the check could not finish. Read the setup error, `DRIFT`, `OUT OF SYNC`, or `VACUOUS` message.

Run `--prove --out DIR`, then use /statechart on the copied spec with each generated config. The reach configs are expected to break their negated witnesses, so a passing run prints `BREAKS` for each guard. Check each shortest failure path against the source actions and `--repro`. If a path requires a step the code cannot take, correct the model and its coverage entry.

## Code the check reads

Both covered files are under `services/gateway/`. Two separate checks guard them, and they cover different things.

The SHA-256 pins cover every byte of both files. Any edit gives `DRIFT` and exit `2` until the change is read against the model and the pin is replaced. The pins stay valid across squash merges and rebases. A pin records that this exact content was reviewed. It checks nothing about what the code does.

| Covered file | Reviewed SHA-256 |
| --- | --- |
| `gateway_usage.py` | `45d52015821d3da3d162a1c078d2b7362a5b82198364deb0092d14edeabce6d5` |
| `gateway_runtime.py` | `b711c8b373ca000ae7d39e0d845ce15d5482c61930918ab16ce9fc886588d7bf` |

The syntax-tree checks cover only the shapes below, ignoring comments and docstrings. They set the three code facts that TLC runs with.

- `ReloadsLedger=TRUE` needs one `self._reload()` statement in the constructor and `self.flush_summary()` as its last statement. No restored field may be used after the reload, which also catches `.clear()`, a subscript store, and `del`. `_reload` must call `_load_summary` and `_load_events` once each. Together the three must touch every restored field and read the summary, its `exact_usd` and `reservations`, and the event log. After both loaders, `_reload` must run `if self.model_inflight: self.model_accounting_incomplete = True`, so a recovered reservation stops admission. The summary writer must save exact spend and both reservation maps.
- `AdmissionChecksIncomplete=TRUE` and `ReserveChecksIncomplete=TRUE` each need one `if self.model_accounting_incomplete:` whose whole body raises `BudgetExceeded` with the code `model_accounting_incomplete`, in `admit_model` and in `reserve`. A check that does anything else gives `OUT OF SYNC`. So does removing only one of the two.
- `admit_model` must count through `reserve("model_requests", save=False)` and write the summary exactly once, and `reserve` must write only under `if save:`, so the request count and its hold are saved together.
- `gateway_runtime.py` must import `UsageLedger` from `gateway_usage` and construct it exactly once in `Gateway.__init__`.

The syntax-tree checks do not follow calls into other functions, and they do not read what the loaders compute: how totals are compared, validated, or rounded. They read nothing else in `gateway_runtime.py`. The replay and `services/gateway/tests/test_usage_ledger_restart.py` cover that behavior, and the pins flag any edit to it. `--allow-drift` runs the same checks on covered code that is not yet pinned.

| File and source | Model action or observed fact |
| --- | --- |
| `gateway_runtime.py:171–175`, `Gateway.__init__` | `Restart` constructs a `UsageLedger` with the run ID and usage directory from the environment. |
| `gateway_usage.py:336–373`, `UsageLedger.__init__` | `ReloadsLedger=TRUE`. The constructor sets empty defaults, calls `_reload` on line 368, and only then writes the event token and `summary.json`. |
| `gateway_usage.py:375–546`, `_reload`, `_load_summary`, `_load_events` | `RecoveredLedger`. `_load_summary` restores counts, exact spend, exact reservations, and the latch from `summary.json`. It refuses `NaN` and `Infinity` everywhere in the summary except `evaluation.best_score`, which reloads as no score, and it reloads a negative `evaluation.submissions_limit` as no limit. `_load_events` reads every line of `events.jsonl` under an exclusive lock, applies each event ID's evaluation state once, latches when an accounting event has no budget cost or no usage receipt, and restores a missing final newline on line 527, after every record and total has passed and only on the file it read. `_reload` latches on line 401 when a reservation was restored and takes the larger of the summary and event totals on lines 403–407. Damaged records or another run's records raise `ValueError`. |
| `gateway_usage.py:548–593`, snapshot and summary methods | `Snapshot`. `_write_summary_locked` saves the request count, the unrounded spend under `exact_usd`, and each active reservation's USD and token hold under `reservations`, in the same atomic replace as the usage snapshot. |
| `gateway_runtime.py:256–268`, `Gateway.admit_model` | Allowlisted traffic uses `UsageLedger.admit_model`. Bounded sizing and admission share its lock. |
| `gateway_usage.py:749–837`, `reserve`, `available_model_usd`, `admit_model` | `Admit`. `AdmissionChecksIncomplete=TRUE` and `ReserveChecksIncomplete=TRUE` on lines 788 and 760. `reserve` enforces the run-wide request limit. Admission subtracts the greater of normalized and budget spend plus all active USD reservations, then saves the request count and the hold in one summary write. If that write fails, it drops both. |
| `gateway_usage.py:869–895` and `gateway_runtime.py:385–391` | `WriteUsage` calls `add_model_usage` to add a debit and replace the summary. Missing budget cost sets the latch at this step. |
| `gateway_usage.py:60–75, 97–111, 663–704, 897–913` and `gateway_runtime.py:463–489` | `AppendAccounting` calls `record` to append `model.accounting` with `budget_usd` and `accounting_method` fields to `events.jsonl` after the summary write. The modeled path does not use `usage.json`. |
| `gateway_usage.py:839–845` and `gateway_runtime.py:514` | `ReleaseReservation` calls `finish_model` to release the hold. A missing usage receipt sets the latch here. |

## Cases the model checks

| Configuration | Behavior | TLC 1.7.4 on the reviewed code |
| --- | --- | --- |
| `scoped` | One process and no replacement. | All five rules hold over 123 generated and 84 distinct states, depth 9. Reaches 4/4 guard states. |
| `restart` | Up to one replacement on the same directory. The replacement reloads the summary and accounting events before publishing its own summary. | All five rules hold over 518 generated and 261 distinct states, depth 10. Reaches 9/9 guard states. |
| `request-limit` | `restart` with a run-wide limit of one request. | All five rules hold over 69 generated and 32 distinct states, depth 6. Reaches 1/1 guard state. |

The five rules are `BudgetRespectsPriorDebits`, `IncompleteLatchSurvivesRestart`, `SummaryMatchesCumulativeEvents`, `InFlightReservationsSurviveRestart`, and `RecoveredAccountingMatchesRun`. The last one requires the ledger's spend, request count, and latch to equal what the run actually did, even when another admission guard would block a request. Both latch rules count a reservation that outlives its gateway as incomplete accounting.

The model covers one run, a cap of two integer dollar units, a run-wide limit of three admissions that the ledger saves and reloads, and a gateway concurrency limit of two one-unit reservations. Every admission uses a dollar unit or latches, so the cap of two stops `scoped` and `restart` before the third request. `request-limit` lowers the limit to one so that it binds first. A valid response debits one unit in each of the normalized and budget counters. A missing receipt or missing budget cost adds zero units and latches accounting at the corresponding write. Thus a positive charge fits its own reservation. The ledger retains a reservation after the charge until `finish_model` releases it.

Each transition is a completed ledger call, construction, or intentional idle. On a single gateway event loop, the finalizer does not yield between writing usage, appending accounting, and releasing the hold. Replacement may cut between those steps, but no other admission or settlement can interleave there. The old process stops and completed writes survive. An idle gateway can stutter only when it has no current work or replacements left and admissions are blocked; deadlock checking stays on.

Recovery restores spend and the request count from the larger of the summary and the event total, because the summary already includes admissions and debits that have no event yet. It keeps saved reservations held, because the old process can no longer settle them, and it latches whenever it restores one. The call behind a restored reservation was cut before its usage receipt or before its release, and the reload does not tell the two apart. A reservation is an admission allowance, not a cap on the provider's charge, so a call that held $1 can have cost $2 and the remaining credits cannot be trusted. Recovery also latches when the summary says incomplete or when a journaled accounting event has no budget cost or no receipt. A replacement that restores no reservation from an intact, complete record admits up to the remaining cap.

The bounds exclude accounted zero-cost requests, positive debits with missing receipts, unequal normalized and budget charges, and charges above a reservation. Because no modeled charge exceeds its reservation, the model states the recovered-reservation latch as a rule and cannot derive it from an overspend. They also exclude legacy and exclusive admission, request ID reuse, token accounting, exceptions midway through settlement, power loss and partial writes, overlapping gateways, and releasing recovered holds. The model always has an intact summary. `services/gateway/tests/test_usage_ledger_restart.py` covers what the model leaves out of recovery:

- A missing or stale summary, which keeps the journaled totals and latches.
- A call that held $1, was cut before its receipt, and cost $2. The replacement keeps the hold and rejects every new request.
- An event log whose last record lost its final newline. The reload restores it before the next append, so the second restart still loads. A log that is refused, or removed or replaced while it is read, is left as it was: not created again, chmodded, or written.
- A summary write that fails during admission or a search, fetch, or request count. The ledger drops that count and hold, so nothing stays reserved and a retry is admitted.
- Spend that survives without rounding, such as $0.9999999996 against a $1 cap.
- Search, fetch, and request limits, and token holds.
- Symlinks, hard links, and pipes in place of either file, and oversized files or lines.
- Damaged or foreign records: non-finite or overflowing numbers, unknown `accounting_method` values, and invalid reservation IDs. An event line may carry `NaN` in content the ledger does not restore, such as a journaled request, so those lines still load. Every number the ledger restores is checked.
- A summary from an earlier gateway whose `evaluation.best_score` is `NaN` or `Infinity` beside real spend. The spend reloads, the saved score is discarded, and the summary is rewritten as strict JSON. The score reloads as none unless the event log holds a finite one, which the reload restores. The same value in any other summary field stops the gateway.
- A summary from an earlier gateway whose `evaluation.submissions_limit` is negative beside real spend. The spend reloads and the limit reloads as none, because live ingestion ignores a negative limit. A limit that is not an integer still stops the gateway.
- A copy of a score event that the log already holds under the same event ID. The reload applies it once, so an older copy does not put back an older best score.
- A journaled missing receipt beside an intact, settled summary with no reservations. The event alone latches.
- A pending summary without saved reservations, a settled summary that still lists reservations, and event sequence and ID continuity.

Recovery assumes crash-only loss: completed writes survive and nothing else edits the usage directory. Under that assumption the summary is never behind the journal, because the ledger saves its summary before it emits any event and saves each admission and debit before that request's accounting event. The ledger therefore treats two states as a lost or rolled-back summary: a missing summary beside events that a ledger wrote, and a summary with fewer requests, fewer tokens, or less published USD than the journal. In both it keeps the larger totals and latches, because the holds and unjournaled debits that the summary carried are unknown. A summary rolled back to a version that is not behind the journal cannot be told apart from an intact one. For example, it may lose only holds or debits that were never journaled. That case is outside what the ledger and this check guarantee.

`scoped` and `restart` must reach concurrent reservations, a fully journaled cap, and both ways to latch incomplete accounting. `restart` must also reach replacement with a journaled debit, a debit present only in the summary, an outstanding reservation, a latched ledger, and a journaled missing receipt that was not yet released. `request-limit` must reach a replacement where the reloaded request count is the only thing that blocks the next admission. After the rules pass, each guard runs separately. Any missing witness produces `VACUOUS` and exit `2`.

## What the check catches

`--repro` calls the real ledger methods directly, without provider traffic. It requires nine restart cases to hold and prints ten `HOLDS` lines, because the first case prints two.

1. It records $2 against a $2 cap, then constructs a replacement on the same directory. The replacement summary still shows $2 with the accounting events unchanged, and it rejects the next admission, so cumulative debits stay at $2.
2. A debit written to the summary but not yet journaled survives.
3. A journaled debit whose reservation was not yet released survives.
4. A missing receipt that was journaled before `finish_model` ran leaves a pending summary. The replacement latches from the event and rejects.
5. A missing receipt that `finish_model` latched still blocks admission after replacement.
6. A missing budget cost still blocks admission after replacement.
7. One active reservation stays held with one credit unreserved. The replacement latches and rejects, because the cut call may have cost more than its reservation.
8. Two active reservations stay held, and the replacement latches and rejects the same way.
9. Three free requests reach the request limit of three. The replacement keeps the count and rejects the next request.

`--prove` requires that replay and all three passing configurations with their reach guards. It then deletes code from a scratch copy twice. Each time the code facts must change as expected, and TLC must break the expected rules. TLC is what catches the break. The seeded replay runs the broken ledger to show that the failure is real: it asserts the broken behavior, prints a `SEEDED REPRO` line, and exits `0`.

Last, `--prove` applies six edits to a scratch copy, and the source checks must refuse each one as `OUT OF SYNC`: clearing a restored map after the reload, resetting a restored count by subscript after the reload, a reload that skips the event log, a reload that does not latch on a recovered reservation, latch checks that no longer reject, and an admission that saves the request count before its hold.

Without the reload call in the constructor, the code facts become `ReloadsLedger=FALSE`. The replacement zeroes the summary and settles another request for cumulative debits of $3 against the $2 cap. TLC breaks every rule in `restart`, each run separately for its shortest trace:

| Rule | `restart` TLC run without the reload | Shortest path in the gateway |
| --- | --- | --- |
| `BudgetRespectsPriorDebits` | 794 generated, 763 distinct, 9 steps | Fill the run's cap, replace the gateway, then admit and debit one more call. |
| `IncompleteLatchSurvivesRestart` | 23 generated, 23 distinct, 3 steps | Admit a call, replace the gateway while that call still holds its reservation, and admit another call. |
| `SummaryMatchesCumulativeEvents` | 42 generated, 42 distinct, 4 steps | Admit a call, write its debit, append its accounting event, and replace the gateway. The replacement summary shows zero. |
| `InFlightReservationsSurviveRestart` | 8 generated, 8 distinct, 2 steps | Admit a call and replace the gateway while that call still holds its reservation. |
| `RecoveredAccountingMatchesRun` | 8 generated, 8 distinct, 2 steps | Admit a call and replace the gateway. The replacement ledger counts zero requests. |

Without both incomplete checks, the code facts become `AdmissionChecksIncomplete=FALSE` and `ReserveChecksIncomplete=FALSE`. The ledger admits a request after setting the latch, with no replacement. `scoped` breaks `IncompleteLatchSurvivesRestart` after 35 generated and 31 distinct states, in 5 steps.

## Update the check

1. Read any covered change that triggers `DRIFT` and map it to the affected model action and its source entry.
2. Update the recognizer, model, and replay for an intended accounting change. Use `--allow-drift` to run them on the changed code.
3. Run the modes above and read the results with /statechart. Update the deliberate breaks and the refused edits if the statements they change move.
4. Replace the SHA-256 pins and the line citations only after checking the match between code and model. Use /maintain-formal-verification-skill to refresh stale coverage.
