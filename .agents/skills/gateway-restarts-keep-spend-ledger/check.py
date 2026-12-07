#!/usr/bin/env python3
"""Check that gateway restarts keep spend limits and prior debits."""
import argparse
import ast
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SPEC = HERE / "GatewayRestartsKeepSpendLedger.tla"
USAGE = "services/gateway/gateway_usage.py"
RUNTIME = "services/gateway/gateway_runtime.py"
# SHA-256 of each covered file as last read against the model.
REVIEWED = {
    USAGE: "8439e3fec4463196c075af649c61afbe6451e1531bdecb5d2c898b2c0104836f",
    RUNTIME: "8cdcbfe1f5d3aaf8d4bc5312cff3187b15b2c5667655feca11abcd7bfb57ae44",
}
TLA2TOOLS_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
REPLAY_ASSERTION_FAILED = 10

BOUNDS = {"Cap": 2, "MaxRequests": 4, "MaxParallel": 2}
LATCH_RULE = "IncompleteLatchSurvivesRestart"
RULES = (
    "NoCallStartsOnceSpendReachesCap",
    "OverrunStaysWithinHeadroom",
    LATCH_RULE,
    "SummaryMatchesCumulativeEvents",
    "InFlightReservationsSurviveRestart",
    "RecoveredAccountingMatchesRun",
)
REACH = (
    "ReachNoConcurrentReservations",
    "ReachNoBudgetCap",
    "ReachNoOverrun",
    "ReachNoMissingBudgetLatch",
    "ReachNoMissingReceiptLatch",
)
REACH_AFTER_RESTART = (
    "ReachNoRestartWithJournaledDebit",
    "ReachNoRestartWithSummaryOnlyDebit",
    "ReachNoRestartWithReservation",
    "ReachNoRestartWithIncomplete",
    "ReachNoRestartWithJournaledMissingReceipt",
)
# Each configuration's constants beyond BOUNDS, and the guard states it must reach.
CONFIGS = {
    "scoped": ({"MaxRestarts": 0}, REACH),
    "restart": ({"MaxRestarts": 1}, REACH + REACH_AFTER_RESTART),
    # One request is the whole limit here, so only the reloaded count can block a second.
    "request-limit": ({"MaxRestarts": 1, "MaxRequests": 1}, ("ReachNoRestartAtRequestLimit",)),
}
LOADERS = ("_load_summary", "_load_events")
LATCH_METHODS = ("check_model_budget", "reserve")
USAGE_METHODS = (
    "__init__", "_reload", *LOADERS, "_usage_snapshot_locked", "_write_summary_locked", "flush_summary",
    "available_model_usd", "check_model_budget", "admit_model", "reserve", "add_model_usage", "finish_model",
    "record", "timeline", "emit", "_apply_event_state_locked",
)
RELOAD = "self._reload()"
HOLD_LATCH = "if self.model_inflight:\n    self.model_accounting_incomplete = True"
RESTORED = {
    "counts", "usd_spent", "budget_usd_spent", "billed_usd_spent", "billed_usd_known",
    "model_inflight", "model_token_inflight", "model_accounting_incomplete",
    "event_sequence", "admission", "evaluation", "external_event_ids", "zero_cost_model_requests",
}


class OutOfSync(Exception):
    pass


def definition(parent, name, scope):
    matches = [node for node in parent.body if isinstance(
        node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    ) and node.name == name]
    if len(matches) != 1:
        raise OutOfSync(f"{scope}.{name} needs one definition")
    return matches[0]


def rejects_incomplete(guard):
    """Whether the whole body of the guard is the incomplete-accounting rejection."""
    raised = guard.body[0].exc if len(guard.body) == 1 and isinstance(guard.body[0], ast.Raise) else None
    return (not guard.orelse and isinstance(raised, ast.Call) and ast.unparse(raised.func) == "BudgetExceeded"
            and any(keyword.arg == "code" and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == "model_accounting_incomplete" for keyword in raised.keywords))


def latch_guards(ledger):
    """The statement in each admission path that rejects new work once accounting is incomplete."""
    guards = {}
    for method in LATCH_METHODS:
        node = definition(ledger, method, "UsageLedger")
        matches = [item for item in ast.walk(node) if isinstance(item, ast.If)
                   and ast.unparse(item.test) == "self.model_accounting_incomplete"]
        if len(matches) > 1:
            raise OutOfSync(f"UsageLedger.{method} has multiple incomplete checks")
        if matches and not rejects_incomplete(matches[0]):
            raise OutOfSync(f"UsageLedger.{method} checks incomplete accounting without rejecting the request")
        guards[method] = matches[0] if matches else None
    return guards


def reload_calls(ledger):
    return [node for node in definition(ledger, "__init__", "UsageLedger").body if ast.unparse(node) == RELOAD]


def own_state(nodes):
    """Names of the self attributes that the statements read or assign."""
    return {item.attr for node in nodes for item in ast.walk(node)
            if isinstance(item, ast.Attribute) and ast.unparse(item.value) == "self"}


def text_constants(node):
    return {item.value for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, str)}


def calls(node, name):
    """How many times the method calls the named function."""
    return sum(isinstance(item, ast.Call) and ast.unparse(item.func) == name for item in ast.walk(node))


def read_facts(root):
    """Recognize how the ledger saves, reloads and enforces its state, or report OUT OF SYNC."""
    usage, runtime = (ast.parse((root / name).read_text()) for name in (USAGE, RUNTIME))
    if not any(isinstance(node, ast.ImportFrom) and node.module == "gateway_usage"
               and node.level == 0 and any(alias.name == "UsageLedger" and alias.asname is None
                                           for alias in node.names)
               for node in runtime.body):
        raise OutOfSync("Gateway no longer imports UsageLedger from gateway_usage")
    gateway = definition(definition(runtime, "Gateway", "gateway_runtime"), "__init__", "Gateway")
    if calls(gateway, "UsageLedger") != 1:
        raise OutOfSync("Gateway.__init__ needs exactly one UsageLedger")
    ledger = definition(usage, "UsageLedger", "gateway_usage")
    methods = {name: definition(ledger, name, "UsageLedger") for name in USAGE_METHODS}

    admission_checks_incomplete, reserve_checks_incomplete = (
        guard is not None for guard in latch_guards(ledger).values())
    if admission_checks_incomplete != reserve_checks_incomplete:
        raise OutOfSync("the check_model_budget and reserve latch checks must both be present or both be removed")
    admit, save = methods["admit_model"], "self._write_summary_locked()"
    if calls(admit, "self.check_model_budget") != 1:
        raise OutOfSync("UsageLedger.admit_model must call self.check_model_budget exactly once")
    counted = [ast.unparse(node) for node in ast.walk(admit)
               if isinstance(node, ast.Call) and ast.unparse(node.func) == "self.reserve"]
    unsaved = [node for node in ast.walk(methods["reserve"])
               if isinstance(node, ast.If) and ast.unparse(node.test) == "save"
               and [ast.unparse(item) for item in node.body] == [save] and not node.orelse]
    if not (counted == ["self.reserve('model_requests', save=False)"] and len(unsaved) == 1
            and calls(methods["reserve"], save[:-2]) == calls(admit, save[:-2]) == 1):
        raise OutOfSync("admit_model must count through reserve(save=False) "
                        "and save the count and its hold in one summary write")

    start = methods["__init__"].body
    reloads = reload_calls(ledger)
    if len(reloads) > 1 or ast.unparse(start[-1]) != "self.flush_summary()":
        raise OutOfSync("UsageLedger.__init__ must reload at most once and publish the summary last")
    # Any use counts, not only assignment: .clear(), a subscript store or del also resets.
    if reloads and (touched := own_state(start[start.index(reloads[0]) + 1:]) & RESTORED):
        raise OutOfSync(f"UsageLedger.__init__ touches {sorted(touched)} after reloading")
    if any(calls(methods["_reload"], f"self.{loader}") != 1 for loader in LOADERS):
        raise OutOfSync(f"UsageLedger._reload must call each of {', '.join(LOADERS)} once")
    reload_body = [ast.unparse(node) for node in methods["_reload"].body]
    loaded = max(index for index, line in enumerate(reload_body) if "self._load_" in line)
    if reload_body[loaded + 1:].count(HOLD_LATCH) != 1:
        raise OutOfSync("UsageLedger._reload must stop admission after it loads a saved reservation")
    if missing := RESTORED - own_state([methods[name] for name in ("_reload", *LOADERS)]):
        raise OutOfSync(f"UsageLedger._reload and its loaders do not restore {sorted(missing)}")
    if (not {"summary.json", "reservations", "exact_usd"} <= text_constants(methods["_load_summary"])
            or "events.jsonl" not in text_constants(methods["_load_events"])):
        raise OutOfSync("the loaders must read the summary, its exact spend and reservations, and the event log")
    writer = methods["_write_summary_locked"]
    if not {"reservations", "exact_usd"} <= text_constants(writer) or not {
            "model_inflight", "model_token_inflight", "usd_spent", "budget_usd_spent"} <= own_state([writer]):
        raise OutOfSync("UsageLedger._write_summary_locked must save exact spend and both reservation maps")

    return {
        "AdmissionChecksIncomplete": admission_checks_incomplete,
        "ReserveChecksIncomplete": reserve_checks_incomplete,
        "ReloadsLedger": bool(reloads),
    }


def tla_value(value):
    return str(value).upper() if isinstance(value, bool) else str(value)


def show(values):
    return ", ".join(f"{key}={tla_value(value)}" for key, value in values.items())


def tools():
    home = os.environ.get("JAVA_HOME")
    java = shutil.which(str(Path(home).expanduser() / "bin/java")) if home else None
    java = java or shutil.which("/opt/homebrew/opt/openjdk/bin/java") or shutil.which("java")
    if not java:
        raise RuntimeError("Set JAVA_HOME to an existing JDK.")
    jar = Path(os.environ.get("TLA2TOOLS_JAR") or "~/.local/share/tlaplus/tla2tools-1.7.4.jar")
    jar = jar.expanduser().resolve()
    digest = hashlib.sha256(jar.read_bytes()).hexdigest()
    if digest != TLA2TOOLS_SHA256:
        raise RuntimeError(f"{jar} has sha256 {digest}, expected {TLA2TOOLS_SHA256}")
    return java, jar


def tlc(java, jar, work, name, constants, invariants):
    cfg = work / f"{name}.cfg"
    log = cfg.with_suffix(".out")
    lines = ["SPECIFICATION Spec", "CONSTANTS"]
    lines += [f"    {key} = {tla_value(value)}" for key, value in constants.items()]
    lines += ["INVARIANTS", "    TypeOK", *[f"    {rule}" for rule in invariants],
              "CHECK_DEADLOCK TRUE", ""]
    cfg.write_text("\n".join(lines))
    with tempfile.TemporaryDirectory(prefix="tlc-meta-") as meta:
        result = subprocess.run(
            [java, "-Xmx256m", "-XX:+UseParallelGC", f"-Djava.io.tmpdir={meta}",
             "-cp", str(jar), "tlc2.TLC", "-workers", "1", "-coverage", "1",
             "-metadir", meta, "-config", str(cfg), SPEC.name],
            cwd=work, capture_output=True, text=True, timeout=120,
        )
    log.write_text(result.stdout + result.stderr)
    broken = re.findall(r"Invariant (\w+) is violated", result.stdout)
    depth = re.search(r"depth of the complete state graph search is (\d+)", result.stdout)
    stats = re.search(r"^(\d+) states generated, (\d+) distinct states found", result.stdout, re.M)
    trace_steps = len(re.findall(r"^State \d+:", result.stdout, re.M)) - 1
    metrics = f"{stats[1]} generated, {stats[2]} distinct" if stats else "no state counts"
    if result.returncode == 12 and len(broken) == 1 and broken[0] in invariants and stats and trace_steps >= 0:
        print(f"  BREAKS {broken[0]} ({metrics}, {trace_steps} steps) {log.name}")
        return broken[0]
    if result.returncode == 0 and not broken and depth and stats and (
            "Model checking completed. No error has been found." in result.stdout):
        print(f"  holds {name} ({metrics}, depth {depth[1]})")
        return None
    errors = [line for line in (result.stdout + result.stderr).splitlines() if line.startswith("Error:")]
    raise RuntimeError(f"TLC {name} exited {result.returncode} without an accepted verdict: "
                       f"{'; '.join(errors) or 'no TLC error message'} (use --out to keep {log.name})")


def run_config(name, facts, java, jar, work, label=None):
    """Return the rules TLC breaks. Passing configurations must also reach every guarded state."""
    label = label or name
    print(f"\n[{label}]", flush=True)
    constants, guards = CONFIGS[name]
    constants = {**BOUNDS, **facts, **constants}
    if constants["MaxRestarts"] and not facts["ReloadsLedger"]:
        # A ledger that forgets breaks every rule. Run each alone for its shortest trace.
        return {result for rule in RULES
                if (result := tlc(java, jar, work, f"{label}-{rule}", constants, (rule,)))}

    broken = tlc(java, jar, work, f"{label}-all", constants, RULES)
    if broken:
        return {broken}
    for guard in guards:
        if tlc(java, jar, work, f"{label}-{guard}", constants, (guard,)) != guard:
            raise RuntimeError(f"VACUOUS: {label} never reaches the state ruled out by {guard}")
    print(f"  reach {len(guards)}/{len(guards)} guard states")
    return set()


# Deliberate break: the ledger statements to delete, the facts that change,
# the configuration that must fail, and the rules TLC must report there.
BREAKS = {
    "reload": (reload_calls, {"ReloadsLedger": False}, "restart", set(RULES)),
    "latch": (lambda ledger: list(latch_guards(ledger).values()),
              {"AdmissionChecksIncomplete": False, "ReserveChecksIncomplete": False}, "scoped", {LATCH_RULE}),
}


# Edits to the ledger source that the source checks must refuse as OUT OF SYNC.
REFUSED = {
    "a restored map cleared after the reload": (RELOAD, RELOAD + "; self.model_inflight.clear()"),
    "a restored count reset by subscript after the reload": (RELOAD, RELOAD + "; self.counts['model_requests'] = 0"),
    "a reload that skips the event log": ("self._load_events()", "{}"),
    "a reload that admits beside a recovered reservation": (
        "        if self.model_inflight:\n            self.model_accounting_incomplete = True\n", ""),
    "latch checks that no longer reject": ('raise BudgetExceeded("model accounting is incomplete"',
                                           'print("model accounting is incomplete"'),
    "the budget check sees incomplete accounting but admits": (
        'raise BudgetExceeded("Model accounting is incomplete; no new calls can start."',
        'print("Model accounting is incomplete; no new calls can start."'),
    "an admission that saves the count before its hold": ('self.reserve("model_requests", save=False)',
                                                          'self.reserve("model_requests")'),
}


def copy_sources(scratch):
    """Copy the ledger sources to scratch and return the copied ledger file."""
    for name in (USAGE, RUNTIME, "services/gateway/gateway_errors.py"):
        target = scratch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    return scratch / USAGE


def refuses(old, new):
    """Return the OUT OF SYNC message for the ledger source with one edit, or None if it is accepted."""
    with tempfile.TemporaryDirectory(prefix="gateway-ledger-refused-") as scratch:
        path = copy_sources(Path(scratch))
        source = path.read_text()
        if old not in source:
            raise OutOfSync(f"the refused edit has nothing to change: {old}")
        path.write_text(source.replace(old, new))
        try:
            read_facts(Path(scratch))
        except OutOfSync as error:
            return str(error)


def seed_break(scratch, select):
    """Copy the ledger sources to scratch and delete the selected statements there."""
    path = copy_sources(scratch)
    source = path.read_text()
    statements = select(definition(ast.parse(source), "UsageLedger", "gateway_usage"))
    if not statements or None in statements:
        raise OutOfSync("the deliberate break has nothing to delete")
    lines = source.splitlines(keepends=True)
    for statement in sorted(statements, key=lambda node: node.lineno, reverse=True):
        del lines[statement.lineno - 1:statement.end_lineno]
    path.write_text("".join(lines))
    return read_facts(scratch)


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def replay(parent, seeded=""):
    """Replay the ledger calls in an isolated interpreter and local directory."""
    import gateway_usage
    from gateway_usage import ADMISSION_RULE, BudgetExceeded, UsageLedger

    cap = BOUNDS["Cap"]

    def new(name):
        return UsageLedger("restart-repro", parent / name)

    def summary(ledger):
        return json.loads((ledger.directory / "summary.json").read_text())

    def snapshot(ledger):
        return summary(ledger)["usage"]

    def expect_spend(ledger, amount):
        usage = snapshot(ledger)
        expect(usage["budget_usd"] == usage["normalized_usd"] == amount,
               f"expected {amount} in both persisted USD counters")

    def events(ledger):
        return ledger.directory / "events.jsonl"

    def event_debits(ledger):
        records = [json.loads(line) for line in events(ledger).read_text().splitlines()]
        return sum(row["data"]["budget_usd"] for row in records if row["kind"] == "model.accounting")

    def reject(ledger, code):
        try:
            ledger.admit_model("blocked")
        except BudgetExceeded as error:
            expect(error.code == code, f"expected {code}, got {error.code}")
        else:
            raise AssertionError(f"expected admission rejection {code}")

    def write_usage(ledger, debit):
        ledger.add_model_usage(billed_tokens=0, normalized_usd=debit or 0,
                               billed_usd=debit, budget_usd=debit)

    def journal(ledger, request, debit, *, receipt=True):
        ledger.record("model", {
            "request_id": request, "billed_tokens": 0, "normalized_usd": debit or 0, "billed_usd": debit,
            "budget_usd": debit, "accounting_method": "gateway" if receipt else "unavailable"})

    def settle(ledger, request, debit, *, receipt=True):
        write_usage(ledger, debit)
        journal(ledger, request, debit, receipt=receipt)
        ledger.finish_model(request, accounted=receipt and debit is not None)

    def spend(name, debits):
        ledger = new(name)
        for index in range(debits):
            ledger.admit_model(f"old-{index}")
            settle(ledger, f"old-{index}", 1)
        return ledger

    if seeded == "latch":
        ledger = new("seeded")
        ledger.admit_model("missing")
        settle(ledger, "missing", None)
        expect(ledger.model_accounting_incomplete, "seed lost the latch itself")
        ledger.admit_model("slipped")
        expect("slipped" in ledger.model_inflight, "seed did not admit after incomplete accounting")
        print("SEEDED REPRO admitted after incomplete accounting without a restart")
        return

    ledger = spend("budget", cap)
    reject(ledger, "model_budget_exhausted")
    before = events(ledger).read_bytes()
    expect_spend(ledger, cap)
    replaced = new("budget")
    expect(events(replaced).read_bytes() == before, "replacement did not preserve previous events")
    if seeded == "reload":
        expect_spend(replaced, 0)
        replaced.admit_model("new")
        settle(replaced, "new", 1)
        expect(event_debits(replaced) == cap + 1, f"seed did not settle {cap + 1} cumulative event debits")
        print(f"SEEDED REPRO replacement zeroed the summary and settled cumulative event spend of {cap + 1}/{cap}")
        return
    expect_spend(replaced, cap)
    print(f"HOLDS budget at {cap}/{cap} blocked admission. Replacement summary keeps {cap} with prior events unchanged")
    reject(replaced, "model_budget_exhausted")
    expect(event_debits(replaced) == cap, f"expected {cap} cumulative event debits")
    print(f"HOLDS replacement rejected another request. Cumulative event spend stays {cap}/{cap}")

    ledger = spend("summary-only", cap - 1)
    ledger.admit_model("unlogged")
    before = events(ledger).read_bytes()
    write_usage(ledger, 1)
    expect_spend(ledger, cap)
    expect(events(ledger).read_bytes() == before, "unlogged debit was already journaled")
    replaced = new("summary-only")
    expect_spend(replaced, cap)
    reject(replaced, "model_accounting_incomplete")
    print(f"HOLDS restart between usage and event writes keeps the unjournaled debit at {cap}/{cap}")

    ledger = new("journaled")
    ledger.admit_model("old")
    write_usage(ledger, 1)
    journal(ledger, "old", 1)
    before = events(ledger).read_bytes()
    replaced = new("journaled")
    expect(snapshot(replaced)["budget_usd"] == 1 and events(replaced).read_bytes() == before,
           "summary fell below the journal before finish_model")
    print("HOLDS replacement summary keeps the 1 debit that an event records before release")

    ledger = new("unreleased-missing-receipt")
    ledger.admit_model("missing")
    write_usage(ledger, 0)
    journal(ledger, "missing", 0, receipt=False)
    expect(snapshot(ledger)["model_accounting_state"] == "pending", "summary latched before finish_model")
    replaced = new("unreleased-missing-receipt")
    expect(replaced.model_accounting_incomplete, "replacement ignored the journaled missing receipt")
    expect(replaced.model_inflight == ledger.model_inflight, "replacement lost the unreleased reservation")
    expect(snapshot(replaced)["model_accounting_state"] == "incomplete", "replacement summary is not incomplete")
    reject(replaced, "model_accounting_incomplete")
    print("HOLDS restart after journaling a missing receipt and before release. "
          "Replacement sets incomplete=True from the event and rejects")

    for label, debit in (("missing receipt", 0), ("missing budget debit", None)):
        ledger = new(label)
        ledger.admit_model("missing")
        if debit is None:
            write_usage(ledger, debit)
        else:
            settle(ledger, "missing", debit, receipt=False)
        reject(ledger, "model_accounting_incomplete")
        expect(snapshot(ledger)["model_accounting_state"] == "incomplete", "latch missing from original summary")
        replaced = new(label)
        expect(replaced.model_accounting_incomplete, "replacement reset the incomplete latch")
        expect(snapshot(replaced)["model_accounting_state"] == "incomplete", "replacement summary lost incomplete")
        reject(replaced, "model_accounting_incomplete")
        print(f"HOLDS {label} set incomplete=True and blocked admission. Replacement keeps the latch and rejects")

    for holds in (1, BOUNDS["MaxParallel"]):
        ledger = new(f"inflight-{holds}")
        for index in range(holds):
            ledger.admit_model(f"old-{index}")
        expect(snapshot(ledger)["model_accounting_state"] == "pending", "original summary did not show pending")
        expect(ledger.available_model_usd() == cap, "an active call held credits")
        replaced = new(f"inflight-{holds}")
        expect(replaced.model_inflight == ledger.model_inflight
               and replaced.model_token_inflight == ledger.model_token_inflight,
               "replacement lost the active reservations")
        expect(replaced.available_model_usd() == cap, "a recovered call held credits")
        expect(snapshot(replaced)["model_accounting_state"] == "incomplete",
               "replacement trusted a call that was cut before its receipt")
        reject(replaced, "model_accounting_incomplete")
        print(f"HOLDS replacement keeps {holds} in-flight reservation(s) and rejects with {cap} credits "
              "unspent because the cut calls' cost is unknown")

    ledger = new("overrun")
    admission = {"rule": ADMISSION_RULE, "spend_cap_usd": cap}
    ledger.record_admission(admission)
    for index in range(cap - 1):
        request = f"old-{index}"
        ledger.admit_model(request)
        settle(ledger, request, 1)
    ledger.admit_model("first-running")
    ledger.admit_model("second-running")
    settle(ledger, "first-running", 1)
    reject(ledger, "model_budget_exhausted")
    settle(ledger, "second-running", 1)
    replaced = new("overrun")
    expect_spend(replaced, cap + 1)
    expect(event_debits(replaced) == cap + 1, "the journal lost the overrun")
    expect(summary(replaced)["admission"] == {**admission, "overrun_usd": 1},
           "replacement lost the admission record or overrun")
    reject(replaced, "model_budget_exhausted")
    print(f"HOLDS running calls settle {cap + 1}/{cap}. Replacement keeps the overrun and rejects")

    limit = BOUNDS["MaxRequests"]
    ledger = new("funded-past-request-limit")
    for index in range(limit + 1):
        request = f"funded-{index}"
        ledger.admit_model(request)
        settle(ledger, request, 0)
    replaced = new("funded-past-request-limit")
    replaced.admit_model("funded-after-restart")
    settle(replaced, "funded-after-restart", 0)
    expect(snapshot(replaced)["model_requests"] == limit + 2, "funded run lost its request count")
    print(f"HOLDS funded run passes {limit} requests before and after restart")

    with patch.dict(os.environ, {"MAX_MODEL_USD": ""}):
        ledger = new("request-limit")
        for index in range(limit):
            ledger.admit_model(f"free-{index}")
            settle(ledger, f"free-{index}", 0)
        reject(ledger, "request_budget_exhausted")
        replaced = new("request-limit")
        expect(snapshot(replaced)["model_requests"] == limit, "replacement reset the request count")
        expect_spend(replaced, 0)
        reject(replaced, "request_budget_exhausted")
    print(f"HOLDS request limit at {limit}/{limit} with no dollar cap. Replacement keeps the count and rejects")

    with patch.object(gateway_usage, "ZERO_COST_MODEL_CALLS", 1):
        ledger = new("zero-cost-limit")
        ledger.admit_model("free")
        settle(ledger, "free", 0)
        reject(ledger, "request_budget_exhausted")
        replaced = new("zero-cost-limit")
        expect_spend(replaced, 0)
        reject(replaced, "request_budget_exhausted")
    print("HOLDS replacement keeps the funded run's zero-cost call stop")


def repro(root, seeded=""):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(HERE), str(root / "services/gateway"))),
               MAX_SEARCHES="1", MAX_FETCHES="1",
               MAX_MODEL_REQUESTS=str(BOUNDS["MaxRequests"]), MAX_MODEL_TOKENS="",
               MAX_MODEL_USD=str(BOUNDS["Cap"]))
    with tempfile.TemporaryDirectory(prefix="gateway-ledger-repro-") as directory:
        subprocess.run(
            [sys.executable, "-B", "-c",
             "from check import REPLAY_ASSERTION_FAILED, replay\n"
             "from pathlib import Path\n"
             "import sys\n"
             "import traceback\n"
             "try:\n"
             "    replay(Path(sys.argv[1]), sys.argv[2])\n"
             "except AssertionError:\n"
             "    traceback.print_exc()\n"
             "    sys.exit(REPLAY_ASSERTION_FAILED)",
             directory, seeded],
            cwd=HERE, env=env, check=True, timeout=120,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--facts", action="store_true", help="check what the gateway ledger does without running TLC")
    mode.add_argument("--repro", action="store_true", help="replay the restart cases with the real gateway ledger")
    mode.add_argument("--only", choices=CONFIGS, help="run one TLC configuration")
    mode.add_argument("--prove", action="store_true",
                      help="check the current code, catch both deliberate breaks and refuse the unreviewed edits")
    parser.add_argument("--allow-drift", action="store_true", help="run on covered code that is not yet reviewed")
    parser.add_argument("--out", type=Path, help="keep TLC configs and logs here (otherwise deleted)")
    args = parser.parse_args()
    try:
        drift = [name for name, digest in REVIEWED.items()
                 if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest]
        if drift:
            print("DRIFT: covered code differs from the reviewed content:\n" + "\n".join(drift),
                  file=sys.stderr, flush=True)
        facts = read_facts(ROOT)
        print("Code facts: " + show(facts), flush=True)
        if drift and not args.allow_drift:
            return 2
        if args.facts:
            return 0
        if args.repro:
            repro(ROOT)
            return 0

        java, jar = tools()
        output = nullcontext(args.out.resolve()) if args.out else tempfile.TemporaryDirectory(
            prefix=f"{HERE.name}-")
        with output as directory:
            work = Path(directory)
            work.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SPEC, work / SPEC.name)
            if args.out:
                print(f"TLC configs and output: {work}", flush=True)
            if args.prove:
                repro(ROOT)

            verdicts = {name: run_config(name, facts, java, jar, work)
                        for name in ((args.only,) if args.only else CONFIGS)}
            if not args.prove:
                return int(any(verdicts.values()))
            if any(verdicts.values()):
                print("PROVE FAILED: a rule breaks on the current code.", file=sys.stderr)
                return 1

            for name, (select, changed, config, expected) in BREAKS.items():
                with tempfile.TemporaryDirectory(prefix="gateway-ledger-break-") as scratch:
                    seeded = seed_break(Path(scratch), select)
                    print(f"\nDeliberate break without the {name}: " + show(seeded), flush=True)
                    if seeded != {**facts, **changed}:
                        print(f"PROVE FAILED: removing the {name} did not change the code facts as expected.",
                              file=sys.stderr)
                        return 1
                    repro(Path(scratch), name)
                if run_config(config, seeded, java, jar, work, f"{config}-without-{name}") != expected:
                    print(f"PROVE FAILED: the check missed the ledger without the {name}.", file=sys.stderr)
                    return 1
            print()
            for name, edit in REFUSED.items():
                if not (message := refuses(*edit)):
                    print(f"PROVE FAILED: the source checks accepted {name}.", file=sys.stderr)
                    return 1
                print(f"REFUSED {name}: {message}")
        print("PROVE PASSED: every rule holds on the current code, the check catches both deliberate breaks, "
              f"and the source checks refuse all {len(REFUSED)} edits.")
        return 0
    except (OutOfSync, SyntaxError) as error:
        print(f"OUT OF SYNC: {error}", file=sys.stderr)
        return 2
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        if error.returncode == REPLAY_ASSERTION_FAILED:
            print("REPRO FAILED: ledger replay assertion failed", file=sys.stderr)
            return 1
        print(f"ERROR: ledger replay exited {error.returncode}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
