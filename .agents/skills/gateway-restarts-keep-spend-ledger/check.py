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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SPEC = HERE / "GatewayRestartsKeepSpendLedger.tla"
SYNC = "4588e59cdbb975361eee13767eecdcfeab1450f3"
COVERED_FILES = ["services/gateway/gateway_usage.py", "services/gateway/gateway_runtime.py"]
TLA2TOOLS_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
REPLAY_ASSERTION_FAILED = 10

BOUNDS = {"Cap": 2, "MaxRequests": 3, "MaxParallel": 2}
RULES = (
    "BudgetRespectsPriorDebits",
    "IncompleteLatchSurvivesRestart",
    "SummaryMatchesCumulativeEvents",
    "InFlightReservationsSurviveRestart",
)
LATCH_RULE = RULES[1]
REACH = (
    "ReachNoConcurrentReservations",
    "ReachNoBudgetCap",
    "ReachNoMissingBudgetLatch",
    "ReachNoMissingReceiptLatch",
)
REACH_AFTER_RESTART = (
    "ReachNoRestartWithJournaledDebit",
    "ReachNoRestartWithSummaryOnlyDebit",
    "ReachNoRestartWithReservation",
    "ReachNoRestartWithIncomplete",
)
CONFIGS = ("restart", "scoped", "fix")
USAGE_METHODS = (
    "__init__", "_usage_snapshot_locked", "_write_summary_locked", "flush_summary",
    "available_model_usd", "admit_model", "reserve", "add_model_usage", "finish_model",
    "record", "timeline", "emit", "_apply_event_state_locked",
)


class OutOfSync(Exception):
    pass


def definition(parent, name, scope):
    matches = [node for node in parent.body if isinstance(
        node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    ) and node.name == name]
    if len(matches) != 1:
        raise OutOfSync(f"{scope}.{name} needs one definition")
    return matches[0]


def latch_guards(ledger):
    guards = {}
    for method in ("admit_model", "reserve"):
        node = definition(ledger, method, "UsageLedger")
        matches = [item for item in ast.walk(node) if isinstance(item, ast.If)
                   and ast.unparse(item.test) == "self.model_accounting_incomplete"]
        if len(matches) > 1:
            raise OutOfSync(f"UsageLedger.{method} has multiple incomplete checks")
        guards[method] = matches[0] if matches else None
    return guards


def ast_shape(node):
    # Comments and docstrings can drift without invalidating a reviewed model.
    if ast.get_docstring(node) is not None:
        node.body = node.body[1:]
    return ast.dump(node)


def read_facts(root, pinned):
    """Accept the exact covered ASTs, with or without both latch checks."""
    usage, runtime = (ast.parse((root / name).read_text()) for name in COVERED_FILES)
    base_usage, base_runtime = (ast.parse(source) for source in pinned)
    if not any(isinstance(node, ast.ImportFrom) and node.module == "gateway_usage"
               and node.level == 0 and any(alias.name == "UsageLedger" and alias.asname is None
                                           for alias in node.names)
               for node in runtime.body):
        raise OutOfSync("Gateway no longer imports UsageLedger from gateway_usage")
    ledger = definition(usage, "UsageLedger", "gateway_usage")
    base_ledger = definition(base_usage, "UsageLedger", "gateway_usage")
    guards = latch_guards(ledger)
    admission_checks_incomplete = guards["admit_model"] is not None
    reserve_checks_incomplete = guards["reserve"] is not None
    if admission_checks_incomplete != reserve_checks_incomplete:
        raise OutOfSync("the admit_model and reserve latch checks must both be present or both be removed")
    for method, baseline in latch_guards(base_ledger).items():
        if baseline is None:
            raise OutOfSync(f"the sync commit no longer has the UsageLedger.{method} latch check")
        if guards[method] is None:
            for node in ast.walk(definition(base_ledger, method, "UsageLedger")):
                if baseline in getattr(node, "body", ()):
                    node.body.remove(baseline)
                    break

    scopes = (
        (usage, base_usage, "gateway_usage", ("private_directory", "private_file", "append_jsonl_locked")),
        (ledger, base_ledger, "UsageLedger", USAGE_METHODS),
        (definition(runtime, "Gateway", "gateway_runtime"),
         definition(base_runtime, "Gateway", "gateway_runtime"),
         "Gateway", ("__init__", "admit_model", "proxy_model")),
    )
    for current, baseline, scope, names in scopes:
        for name in names:
            if ast_shape(definition(current, name, scope)) != ast_shape(definition(baseline, name, scope)):
                raise OutOfSync(f"{scope}.{name} differs from the recognized AST at {SYNC[:7]}")

    return {
        "AdmissionChecksIncomplete": admission_checks_incomplete,
        "ReserveChecksIncomplete": reserve_checks_incomplete,
        "ReloadsLedger": False,
    }


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          capture_output=True, text=True, timeout=120).stdout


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


def run_config(name, facts, java, jar, work):
    print(f"\n[{name}]", flush=True)
    constants = {**BOUNDS, **facts, "MaxRestarts": int(name != "scoped")}
    rules = RULES
    if name == "fix":
        constants["ReloadsLedger"] = True
        rules += ("RecoveredAccountingMatchesRun",)
    if name == "restart":
        return {result for rule in rules
                if (result := tlc(java, jar, work, f"{name}-{rule}", constants, (rule,)))}

    broken = tlc(java, jar, work, f"{name}-all", constants, rules)
    if broken:
        return {broken}
    guards = REACH + (REACH_AFTER_RESTART if name == "fix" else ())
    for guard in guards:
        if tlc(java, jar, work, f"{name}-{guard}", constants, (guard,)) != guard:
            raise RuntimeError(f"VACUOUS: {name} never reaches the state ruled out by {guard}")
    print(f"  reach {len(guards)}/{len(guards)} guard states")
    return set()


def seed_break(scratch, pinned):
    """Delete both latch rejections. admit_model calls reserve under the same lock."""
    for name in COVERED_FILES:
        target = scratch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    shutil.copyfile(ROOT / "services/gateway/gateway_errors.py",
                    scratch / "services/gateway/gateway_errors.py")
    path = scratch / COVERED_FILES[0]
    source = path.read_text()
    ledger = definition(ast.parse(source), "UsageLedger", "gateway_usage")
    guards = tuple(latch_guards(ledger).values())
    if any(guard is None for guard in guards):
        raise OutOfSync("seed needs both incomplete-accounting rejections")
    lines = source.splitlines(keepends=True)
    for guard in sorted(guards, key=lambda node: node.lineno, reverse=True):
        del lines[guard.lineno - 1:guard.end_lineno]
    path.write_text("".join(lines))
    return read_facts(scratch, pinned)


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def replay(parent, *, seeded=False):
    """Replay the ledger calls in an isolated interpreter and local directory."""
    from gateway_usage import BudgetExceeded, UsageLedger

    def new(name):
        return UsageLedger("restart-repro", parent / name)

    def snapshot(ledger):
        return json.loads((ledger.directory / "summary.json").read_text())["usage"]

    def expect_spend(ledger, amount):
        usage = snapshot(ledger)
        expect(usage["budget_usd"] == usage["normalized_usd"] == amount,
               f"expected {amount} in both persisted USD counters")

    def events(ledger):
        return ledger.directory / "events.jsonl"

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

    def settle(ledger, request, debit, *, receipt=True):
        write_usage(ledger, debit)
        ledger.record("model", {"request_id": request, "budget_usd": debit})
        ledger.finish_model(request, accounted=receipt and debit is not None)

    if seeded:
        ledger = new("seeded")
        ledger.admit_model("missing")
        settle(ledger, "missing", None)
        expect(ledger.model_accounting_incomplete, "seed lost the latch itself")
        ledger.admit_model("slipped")
        expect("slipped" in ledger.model_inflight, "seed did not admit after incomplete accounting")
        print("SEEDED REPRO admitted after incomplete accounting without a restart")
        return

    ledger = new("budget")
    cap = BOUNDS["Cap"]
    for index in range(cap):
        request = f"old-{index}"
        ledger.admit_model(request)
        settle(ledger, request, 1)
    reject(ledger, "model_budget_exhausted")
    before = events(ledger).read_bytes()
    expect_spend(ledger, cap)
    replaced = new("budget")
    expect_spend(replaced, 0)
    expect(events(replaced).read_bytes() == before, "replacement did not preserve previous events")
    print(f"REPRO budget at {cap}/{cap} blocked admission. Replacement summary spend 0 with prior events unchanged")
    replaced.admit_model("new")
    settle(replaced, "new", 1)
    records = [json.loads(line) for line in events(replaced).read_text().splitlines()]
    debits = sum(row["data"]["budget_usd"] for row in records if row["kind"] == "model.accounting")
    expect(debits == cap + 1, f"expected {cap + 1} cumulative event debits, got {debits}")
    print(f"REPRO replacement settled another request for cumulative event spend of {debits}/{cap}")

    ledger = new("summary-only")
    for index in range(cap - 1):
        request = f"old-{index}"
        ledger.admit_model(request)
        settle(ledger, request, 1)
    ledger.admit_model("unlogged")
    before = events(ledger).read_bytes()
    write_usage(ledger, 1)
    expect_spend(ledger, cap)
    expect(events(ledger).read_bytes() == before, "unlogged debit was already journaled")
    replaced = new("summary-only")
    expect_spend(replaced, 0)
    replaced.admit_model("new")
    write_usage(replaced, 1)
    expect_spend(replaced, 1)
    print(f"REPRO restart between usage and event writes also allowed {cap + 1}/{cap} in total debits")

    ledger = new("journaled")
    ledger.admit_model("old")
    write_usage(ledger, 1)
    ledger.record("model", {"request_id": "old", "budget_usd": 1})
    before = events(ledger).read_bytes()
    replaced = new("journaled")
    expect(snapshot(replaced)["budget_usd"] == 0 and events(replaced).read_bytes() == before,
           "summary did not fall below the journal before finish_model")
    print("REPRO replacement summary spend 0 while an event still records 1 debit before release")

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
        expect(not replaced.model_accounting_incomplete, "replacement did not reset the incomplete latch")
        expect(snapshot(replaced)["model_accounting_state"] == "settled", "replacement summary still shows incomplete")
        replaced.admit_model("new")
        print(f"REPRO {label} set incomplete=True and blocked admission. Replacement cleared the latch and admitted")

    for holds in (1, BOUNDS["MaxParallel"]):
        ledger = new(f"inflight-{holds}")
        for index in range(holds):
            ledger.admit_model(f"old-{index}")
        expect(snapshot(ledger)["model_accounting_state"] == "pending", "original summary did not show pending")
        expect(ledger.available_model_usd() == cap - holds, "original reservations did not hold credits")
        replaced = new(f"inflight-{holds}")
        expect(not replaced.model_inflight, "replacement kept the active reservations")
        expect(snapshot(replaced)["model_accounting_state"] == "settled", "replacement summary still shows pending")
        expect(replaced.available_model_usd() == cap, "replacement did not free the reserved credits")
        replaced.admit_model("new")
        print(f"REPRO {holds} in-flight reservation(s) held {holds}/{cap} credits. Replacement kept 0 and admitted")


def repro(root, *, seeded=False):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(HERE), str(root / "services/gateway"))),
               MAX_SEARCHES="1", MAX_FETCHES="1",
               MAX_MODEL_REQUESTS=str(BOUNDS["MaxRequests"]), MAX_MODEL_TOKENS="",
               MAX_MODEL_USD=str(BOUNDS["Cap"]), DUNGENESS_MAX_PARALLEL_REQUESTS=str(BOUNDS["MaxParallel"]),
               DUNGENESS_REQUEST_RESERVATION_USD="1")
    with tempfile.TemporaryDirectory(prefix="gateway-ledger-repro-") as directory:
        subprocess.run(
            [sys.executable, "-B", "-c",
             "from check import REPLAY_ASSERTION_FAILED, replay\n"
             "from pathlib import Path\n"
             "import sys\n"
             "import traceback\n"
             "try:\n"
             "    replay(Path(sys.argv[1]), seeded=sys.argv[2] == '1')\n"
             "except AssertionError:\n"
             "    traceback.print_exc()\n"
             "    sys.exit(REPLAY_ASSERTION_FAILED)",
             directory, str(int(seeded))],
            cwd=HERE, env=env, check=True, timeout=120,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--facts", action="store_true", help="check what the gateway ledger does without running TLC")
    mode.add_argument("--repro", action="store_true", help="reproduce the restart failures with the real gateway ledger")
    mode.add_argument("--only", choices=CONFIGS, help="run one TLC configuration")
    mode.add_argument("--prove", action="store_true", help="check the known results and catch a deliberately added failure")
    parser.add_argument("--allow-drift", action="store_true", help="accept reviewed Git drift, with exact ASTs still checked")
    parser.add_argument("--out", type=Path, help="keep TLC configs and logs here (otherwise deleted)")
    args = parser.parse_args()
    try:
        changed = git("diff", "--name-status", SYNC, "--", *COVERED_FILES).strip()
        pinned = [git("show", f"{SYNC}:{name}") for name in COVERED_FILES]
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        print(f"DRIFT: cannot compare covered code to {SYNC}: {error}", file=sys.stderr)
        return 2
    if changed:
        print(f"DRIFT: covered code differs from {SYNC}:\n{changed}", file=sys.stderr, flush=True)
    try:
        facts = read_facts(ROOT, pinned)
        print("Code facts: " + show(facts), flush=True)
        print("Source matches how the gateway starts the ledger, subtracts held credits, writes spending "
              "to the summary and event log, and releases reservations.", flush=True)
        if changed and not args.allow_drift:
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

            expected = {"restart": set(RULES), "scoped": set(), "fix": set()}
            if verdicts != expected:
                print("PROVE FAILED: the restart findings or passing cases differ from the expected results.",
                      file=sys.stderr)
                return 1
            with tempfile.TemporaryDirectory(prefix="gateway-ledger-seed-") as seed_directory:
                scratch = Path(seed_directory)
                seeded = seed_break(scratch, pinned)
                print("Seeded facts: " + show(seeded), flush=True)
                repro(scratch, seeded=True)
                print("\n[scoped with seeded latch removal]", flush=True)
                constants = {**BOUNDS, **seeded, "MaxRestarts": 0}
                broken = tlc(java, jar, work, "scoped-seed", constants, (LATCH_RULE,))
        if broken != LATCH_RULE:
            print("PROVE FAILED: the check missed the seeded failure without a restart.", file=sys.stderr)
            return 1
        print("PROVE PASSED: the known results match and the check catches the seeded failure.")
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
