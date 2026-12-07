---
name: gateway-restarts-keep-spend-ledger
description: Check that gateway restarts keep spend limits and prior debits after changes to request admission, reservations, or how the gateway saves or loads spending records.
---

# Gateway restarts keep the spend ledger

A replacement gateway keeps the run's prior spend, admission settings and
active request IDs. It blocks new calls when it restores an incomplete
accounting flag or a pending call. The cost of a pending call is unresolved
because the old process stopped before usage arrived or before release.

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

Use `--only scoped`, `--only restart`, or `--only request-limit` for one configuration. Use `--out DIR` to keep generated configs and logs in scratch; otherwise they are deleted on exit. The checker runs separately from `make verify`. CI runs `--repro --allow-drift` on Python 3.12.

- The default run exits `0` when every rule holds in all three configurations and every guard state is reached. It exits `1` when TLC breaks a rule.
- `--prove` is the self-check. It exits `0` when the current code passes the replay and all three configurations, the check catches both deliberate breaks, and the source checks refuse seven edits. It exits `1` when those results differ.
- `--facts` and `--repro` exit `0` when the source checks and requested replay pass. A replay assertion failure exits `1`.
- Exit `2` means the check could not finish. Read the setup error, `DRIFT`, `OUT OF SYNC`, or `VACUOUS` message.

Run `--prove --out DIR`, then use /statechart on the copied spec with each generated config. The reach configs are expected to break their negated witnesses, so a passing run prints `BREAKS` for each guard. Check each shortest failure path against the source actions and `--repro`. If a path requires a step the code cannot take, correct the model and its coverage entry.

## Code the check reads

Both covered files are under `services/gateway/`. Two separate checks guard them, and they cover different things.

The SHA-256 pins cover every byte of both files. Any edit gives `DRIFT` and exit `2` until the change is read against the model and the pin is replaced. The pins stay valid across squash merges and rebases. A pin records that this exact content was reviewed. It checks nothing about what the code does.

| Covered file | Reviewed SHA-256 |
| --- | --- |
| `gateway_usage.py` | `8439e3fec4463196c075af649c61afbe6451e1531bdecb5d2c898b2c0104836f` |
| `gateway_runtime.py` | `8cdcbfe1f5d3aaf8d4bc5312cff3187b15b2c5667655feca11abcd7bfb57ae44` |

The syntax-tree checks cover only the shapes below, ignoring comments and docstrings. They set the three code facts that TLC runs with.

- `ReloadsLedger=TRUE` needs one `self._reload()` statement in the constructor and `self.flush_summary()` as its last statement. No restored field may be used after the reload, which also catches `.clear()`, a subscript store, and `del`. `_reload` must call `_load_summary` and `_load_events` once each. Together the three must touch every restored field and read the summary, its `exact_usd` and `reservations`, and the event log. After both loaders, `_reload` must run `if self.model_inflight: self.model_accounting_incomplete = True`, so a recovered reservation stops admission. The summary writer must save exact spend and both reservation maps.
- `AdmissionChecksIncomplete=TRUE` and `ReserveChecksIncomplete=TRUE` each need one `if self.model_accounting_incomplete:` whose whole body raises `BudgetExceeded` with the code `model_accounting_incomplete`, in `check_model_budget` and in `reserve`. A check that does anything else gives `OUT OF SYNC`. So does removing only one of the two.
- `admit_model` must call `self.check_model_budget()` exactly once. It must count through `reserve("model_requests", save=False)` and write the summary exactly once, and `reserve` must write only under `if save:`, so the request count and its hold are saved together.
- `gateway_runtime.py` must import `UsageLedger` from `gateway_usage` and construct it exactly once in `Gateway.__init__`.

The syntax-tree checks do not follow calls into other functions, and they do not read what the loaders compute: how totals are compared, validated, or rounded. They read nothing else in `gateway_runtime.py`. The replay and `services/gateway/tests/test_usage_ledger_restart.py` cover that behavior, and the pins flag any edit to it. `--allow-drift` runs the same checks on covered code that is not yet pinned.

| File and source | Model action or observed fact |
| --- | --- |
| `gateway_runtime.py:189–248`, `Gateway.__init__` | `Restart` constructs the ledger with the run ID and usage directory. The gateway validates access and the proxy, records admission, then logs model access. |
| `gateway_usage.py:343–383`, `UsageLedger.__init__` | `ReloadsLedger=TRUE`. The constructor sets empty defaults, reloads, writes the event token and publishes the summary. |
| `gateway_usage.py:385–562`, `_reload`, `_load_summary`, `_load_events` | `RecoveredLedger`. The summary restores exact spend, reservations and the incomplete flag. The event log restores accounting totals, the count of zero-cost calls, evaluation state and the latest finite admission record. The ledger takes the greater saved totals and blocks on any recovered reservation or incomplete usage. It rejects damaged and foreign records. |
| `gateway_usage.py:564–624`, snapshot and summary methods | `Snapshot` saves the exact USD counters, active request IDs and token holds in one atomic replace. It includes the latest admission record and recomputes overrun when the journal has an admission record. |
| `gateway_runtime.py:257–339`, `Gateway.admit_model` and `wait_for_model_slot` | The gateway applies token sizing only with a token cap. Each waiting call rechecks settled spend before it uses `UsageLedger.admit_model`. |
| `gateway_usage.py:780–870`, `reserve`, `available_model_usd`, `check_model_budget`, `admit_model` | `Admit` checks the incomplete flag, settled list-price spend, token caps and capacity. The request count limits runs without a dollar cap. Funded runs count settled zero-cost calls. The ledger saves the count and active request ID together and rolls both back on a write failure. |
| `gateway_usage.py:902–930` and `gateway_runtime.py:454–460` | `WriteUsage` records list-price spend. A missing legacy budget debit sets the incomplete flag at this step. |
| `gateway_usage.py:694–735` and `gateway_runtime.py:532–558` | `AppendAccounting` writes the usage receipt and charge fields to `events.jsonl` after the summary. |
| `gateway_usage.py:872–878` and `gateway_runtime.py:583–584` | `ReleaseReservation` removes the active request ID and any token hold. Missing usage sets the incomplete flag. |

## Cases the model checks

| Configuration | Behavior | TLC 1.7.4 on the reviewed code |
| --- | --- | --- |
| `scoped` | One gateway process. | Six rules hold over 353 generated and 230 distinct states, depth 13. Reaches 5/5 guard states. |
| `restart` | Up to one replacement on the same directory. | Six rules hold over 1,504 generated and 772 distinct states, depth 14. Reaches 10/10 guard states. |
| `request-limit` | An uncapped run limited to one request. | Six rules hold over 67 generated and 32 distinct states, depth 6. Reaches 1/1 guard state. |

The six rules are `NoCallStartsOnceSpendReachesCap`,
`OverrunStaysWithinHeadroom`, `IncompleteLatchSurvivesRestart`,
`SummaryMatchesCumulativeEvents`, `InFlightReservationsSurviveRestart` and
`RecoveredAccountingMatchesRun`. The last rule compares the ledger's spend,
request count and incomplete flag with the actual run history.

The funded model uses a cap of two integer units and two active places. It
bounds the search at four admissions, which allows the reload break to reach
the forbidden spend of four units. Each charged call debits one unit at
settlement. Active calls hold no dollars. A missing receipt or missing budget
debit contributes zero units and sets the incomplete flag. The one-request
configuration cannot reach the dollar cap and represents a count-only run.

Each transition is a completed ledger call, construction, or intentional idle. On a single gateway event loop, the finalizer does not yield between writing usage, appending accounting, and releasing the hold. Replacement may cut between those steps, but no other admission or settlement can interleave there. The old process stops and completed writes survive. An idle gateway can stutter only when it has no current work or replacements left and admissions are blocked; deadlock checking stays on.

Recovery takes the larger of the summary and event totals because the summary
can include admissions and debits that have no event yet. It retains pending
request IDs and blocks new calls until accounting is known. It also blocks
when the summary or journal records incomplete accounting.

The model uses intact summaries and one-unit charges. It leaves out zero-cost
receipts, unequal normalized and budget debits, variable debits, token holds,
request ID reuse, partial writes, overlapping processes and release of recovered
requests. The replay checks the admission record, overrun and zero-cost call stop on the real ledger.
`services/gateway/tests/test_usage_ledger_restart.py` covers these recovery cases.

- A missing or stale summary, which keeps the journaled totals and latches.
- A pending call costs $2 before its receipt arrives. The replacement keeps its request ID and rejects every new request.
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

`scoped` and `restart` must reach concurrent calls, a fully journaled cap, an overrun and both ways to flag incomplete accounting. `restart` must also reach replacement with a journaled debit, a debit present only in the summary, an outstanding reservation, a latched ledger, and a journaled missing receipt that was not yet released. `request-limit` must reach a replacement where the reloaded request count is the only thing that blocks the next admission. After the rules pass, each guard runs separately. Any missing witness produces `VACUOUS` and exit `2`.

## What the check catches

`--repro` calls the real ledger methods directly, without provider traffic. It checks twelve restart cases and prints thirteen `HOLDS` lines because the first case prints two.

1. It records $2 against a $2 cap, then constructs a replacement on the same directory. The replacement summary still shows $2 with the accounting events unchanged, and it rejects the next admission, so cumulative debits stay at $2.
2. A debit written to the summary but not yet journaled survives.
3. A journaled debit whose reservation was not yet released survives.
4. A missing receipt that was journaled before `finish_model` ran leaves a pending summary. The replacement latches from the event and rejects.
5. A missing receipt that `finish_model` latched still blocks admission after replacement.
6. A missing budget cost still blocks admission after replacement.
7. A replacement preserves one pending request and rejects new calls despite the full dollar balance.
8. A replacement preserves two pending requests and rejects new calls with the same balance.
9. Running calls settle three units against a cap of two. The replacement keeps the overrun and rejects.
10. A funded run passes its request count before and after replacement.
11. Four free requests reach the count limit on a run without a dollar cap. The replacement keeps the count and rejects.
12. A funded run reaches the zero-cost call ceiling. The replacement restores the count from the journal and rejects.

`--prove` checks the replay, the three configurations and their reach guards.
It deletes code in scratch twice. Each deletion changes the expected source
facts, and TLC finds the expected failure. The separate seeded replay shows
the broken behavior on the edited ledger.

The source checks also refuse seven edits. Two reset restored fields, two
skip part of recovery, two allow a request after accounting becomes incomplete,
and one saves the request count before its active request ID.

Removing reload sets `ReloadsLedger=FALSE`. The real ledger then forgets spend
and settles one more call, bringing cumulative spend to three units against
a two-unit cap. TLC checks the six rules separately for the shortest failures.

| Rule | Generated / distinct | Steps | Failure |
| --- | --- | --- | --- |
| `NoCallStartsOnceSpendReachesCap` | 504 / 493 | 8 | The replacement starts a call after the run reaches its cap. |
| `OverrunStaysWithinHeadroom` | 5,563 / 5,113 | 13 | Calls settle four units across a replacement. |
| `IncompleteLatchSurvivesRestart` | 23 / 23 | 3 | The replacement starts a call after losing a pending request ID. |
| `SummaryMatchesCumulativeEvents` | 42 / 42 | 4 | The new summary falls below a journaled debit. |
| `InFlightReservationsSurviveRestart` | 8 / 8 | 2 | The replacement loses a pending request ID. |
| `RecoveredAccountingMatchesRun` | 8 / 8 | 2 | The replacement resets the request count. |

Removing both incomplete checks lets a call start after the flag is set.
In `scoped`, TLC breaks `IncompleteLatchSurvivesRestart` after 35 generated
and 31 distinct states, in 5 steps.

## Update the check

1. Read any covered change that triggers `DRIFT` and map it to the affected model action and its source entry.
2. Update the recognizer, model, and replay for an intended accounting change. Use `--allow-drift` to run them on the changed code.
3. Run the modes above and read the results with /statechart. Update the deliberate breaks and the refused edits if the statements they change move.
4. Replace the SHA-256 pins and the line citations only after checking the match between code and model. Use /maintain-formal-verification-skill to refresh stale coverage.
