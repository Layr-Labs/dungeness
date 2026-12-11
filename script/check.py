#!/usr/bin/env python3
"""Run offline component checks in the selected locked Python environment."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
from fnmatch import fnmatch
import io
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time
import tomllib
import unittest
from unittest import loader


ROOT = Path(__file__).resolve().parents[1]
SUITES = ("tests", "services/gateway/tests", "tools/transcripts")
JOBS_ENV = "DUNGENESS_CHECK_JOBS"
TIMEOUT_ENV = "DUNGENESS_CHECK_TIMEOUT_SECONDS"
TEST_PATTERN = "test*.py"
# More workers can contend with the gateway's short deadline tests.
DEFAULT_MAX_JOBS = 4
DEFAULT_TARGET_TIMEOUT_SECONDS = 120.0
# The policy module takes longer than any other target. Start it before the queue.
SLOWEST_TARGET = Path("services/gateway/tests/test_request_policy.py")


class WorkerTimeoutError(TimeoutError):
    def __init__(self, target, timeout, completed):
        super().__init__(f"timed out after {timeout:g}s")
        self.target = target
        self.timeout = timeout
        self.completed = completed


def suite_targets(directory):
    start = ROOT / directory
    try:
        children = sorted(start.iterdir())
    except OSError:
        return [Path(directory)]
    if any(child.is_dir() and (child / "__init__.py").is_file() for child in children):
        return [Path(directory)]
    return [
        child.relative_to(ROOT) for child in children
        if fnmatch(child.name, TEST_PATTERN) and loader.VALID_MODULE_NAME.match(child.name)
        and child.is_file()
    ] or [Path(directory)]


class WorkerResult(unittest.TextTestResult):
    def printErrors(self):
        self.progress = self.stream.getvalue()


class ModuleLoader(unittest.TestLoader):
    def __init__(self, target):
        super().__init__()
        self.target = target

    def loadTestsFromModule(self, module, *, pattern=None):
        if pattern == self.target:
            pattern = TEST_PATTERN
        return super().loadTestsFromModule(module, pattern=pattern)


def run_worker(target, report_path):
    if not sys.flags.safe_path:
        sys.path[0] = str(ROOT)
    directory = target.parent if target.suffix == ".py" else target
    arguments = [str(Path(unittest.__file__).with_name("__main__.py")),
                 "discover", "-s", str(directory)]
    test_loader = unittest.TestLoader()
    if directory != target:
        if not (ROOT / target).is_file():
            raise FileNotFoundError(target)
        arguments.extend(["-p", target.name])
        test_loader = ModuleLoader(target.name)
    sys.argv = arguments
    runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=WorkerResult,
                                     warnings=None if sys.warnoptions else "default")
    result = unittest.main(module=None, testRunner=runner, testLoader=test_loader, exit=False).result
    report = {
        "tests_run": result.testsRun,
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": [result.getDescription(test) for test in result.unexpectedSuccesses],
        "failures": [(result.getDescription(test), trace) for test, trace in result.failures],
        "errors": [(result.getDescription(test), trace) for test, trace in result.errors],
        "progress": result.progress,
    }
    report_path.write_text(json.dumps(report), encoding="utf-8")
    return int(not result.wasSuccessful())


async def run_target(target, report_path, environment, slots, timeout=DEFAULT_TARGET_TIMEOUT_SECONDS):
    async with slots:
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            started = time.perf_counter()
            launch = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, str(ROOT / "script/check.py"), "--_worker", str(target), str(report_path),
                cwd=ROOT, env=environment, stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                process_group=0 if os.name == "posix" else None,
            ))
            process = None
            timed_out = False
            try:
                try:
                    process = await asyncio.shield(launch)
                except asyncio.CancelledError:
                    process = await launch
                    raise
                try:
                    await asyncio.wait_for(process.wait(), timeout=timeout)
                except TimeoutError:
                    timed_out = True
            finally:
                if process is not None and process.returncode is None:
                    with suppress(ProcessLookupError, PermissionError):
                        if os.name == "posix":
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except PermissionError:
                                process.kill()
                        else:
                            process.kill()
                    await process.wait()
            stdout.seek(0)
            stderr.seek(0)
            completed = subprocess.CompletedProcess(target, process.returncode, stdout.read(), stderr.read())
            if timed_out:
                raise WorkerTimeoutError(target, timeout, completed)
            return completed, started, time.perf_counter()


def read_report(report_path, returncode):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        raise ValueError("expected an object")
    for key in ("tests_run", "skipped", "expected_failures"):
        if type(report.get(key)) is not int or report[key] < 0:
            raise ValueError(f"invalid {key}")
    if not isinstance(report.get("progress"), str):
        raise ValueError("invalid progress")
    if not isinstance(report.get("unexpected_successes"), list) or not all(
        isinstance(item, str) for item in report["unexpected_successes"]
    ):
        raise ValueError("invalid unexpected successes")
    for key in ("failures", "errors"):
        if not isinstance(report.get(key), list) or not all(
            isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) for part in item)
            for item in report[key]
        ):
            raise ValueError(f"invalid {key}")
    if returncode != int(bool(report["failures"] or report["errors"] or report["unexpected_successes"])):
        raise ValueError("result does not match worker exit code")
    return report


def print_suite_errors(reports):
    output = sys.stderr
    separator1 = unittest.TextTestResult.separator1
    separator2 = unittest.TextTestResult.separator2
    counts = {}
    for key, label in (("errors", "ERROR"), ("failures", "FAIL")):
        details = [item for report in reports for item in report[key]]
        counts[key] = len(details)
        for test, trace in details:
            print(separator1, f"{label}: {test}", separator2, trace, sep="\n", file=output)
    unexpected = [test for report in reports for test in report["unexpected_successes"]]
    if unexpected:
        print(separator1, file=output)
        for test in unexpected:
            print(f"UNEXPECTED SUCCESS: {test}", file=output)
    counts["unexpected_successes"] = len(unexpected)
    return counts


def print_suite_result(reports, elapsed):
    output = sys.stderr
    separator2 = unittest.TextTestResult.separator2
    print("".join(report["progress"] for report in reports), file=output)
    counts = print_suite_errors(reports)
    run = sum(report["tests_run"] for report in reports)
    skipped = sum(report["skipped"] for report in reports)
    expected = sum(report["expected_failures"] for report in reports)
    failures, errors = counts["failures"], counts["errors"]
    unexpected = counts["unexpected_successes"]
    status = 1 if failures or errors or unexpected else 0
    result = "FAILED" if status else "OK"
    if not status and not run and not skipped:
        from importlib import import_module
        status = getattr(import_module("unittest.main"), "_NO_TESTS_EXITCODE", 0)
        if status:
            result = "NO TESTS RAN"
    plural = "" if run == 1 else "s"
    print(separator2, f"Ran {run} test{plural} in {elapsed:.3f}s", "", sep="\n", file=output)
    info = [f"{name}={count}" for name, count in (
        ("failures", failures), ("errors", errors), ("skipped", skipped),
        ("expected failures", expected), ("unexpected successes", unexpected),
    ) if count]
    print(f"{result} ({', '.join(info)})" if info else result, file=output, flush=True)
    return status


async def parallel_checks(jobs, environment, timeout=DEFAULT_TARGET_TIMEOUT_SECONDS):
    suites = {directory: suite_targets(directory) for directory in SUITES}
    targets = [target for row in zip_longest(*suites.values()) for target in row if target is not None]
    targets.sort(key=lambda target: target != SLOWEST_TARGET)
    slots = asyncio.Semaphore(jobs)
    with TemporaryDirectory(prefix="dungeness-check-") as directory:
        paths = {target: Path(directory) / f"{index}.json" for index, target in enumerate(targets)}
        tasks = {
            target: asyncio.create_task(run_target(target, paths[target], environment, slots, timeout=timeout))
            for target in targets
        }
        try:
            for suite, group in suites.items():
                print(f"Checking {suite}", flush=True)
                results = await asyncio.shield(
                    asyncio.gather(*(tasks[target] for target in group), return_exceptions=True)
                )
                reports = []
                starts, finishes = [], []
                for target, result in zip(group, results):
                    if isinstance(result, WorkerTimeoutError):
                        for stream, data in ((sys.stdout, result.completed.stdout),
                                             (sys.stderr, result.completed.stderr)):
                            stream.buffer.write(data)
                            stream.buffer.flush()
                        print(
                            f"Check worker for {target} timed out after {result.timeout:g}s",
                            file=sys.stderr,
                        )
                        continue
                    if isinstance(result, Exception):
                        print(f"Check worker for {target} could not run: {result}", file=sys.stderr)
                        continue
                    worker, started, finished = result
                    starts.append(started)
                    finishes.append(finished)
                    for stream, data in ((sys.stdout, worker.stdout), (sys.stderr, worker.stderr)):
                        stream.buffer.write(data)
                        stream.buffer.flush()
                    try:
                        reports.append(read_report(paths[target], worker.returncode))
                    except FileNotFoundError:
                        print(f"Check worker for {target} exited with code {worker.returncode} "
                              "without a result", file=sys.stderr)
                    except (OSError, ValueError) as error:
                        print(f"Check worker for {target} exited with code {worker.returncode} "
                              f"with an invalid result: {error}", file=sys.stderr)
                if len(reports) != len(group):
                    print_suite_errors(reports)
                    return 1
                elapsed = max(finishes) - min(starts)
                if status := print_suite_result(reports, elapsed):
                    return status
        finally:
            if asyncio.current_task().cancelling():
                unfinished = [str(target) for target, task in tasks.items() if not task.done()]
                if unfinished:
                    with suppress(OSError):
                        print(f"Unfinished check targets: {', '.join(unfinished)}", file=sys.stderr, flush=True)
            for task in tasks.values():
                task.cancel()
            reap = asyncio.gather(*tasks.values(), return_exceptions=True)
            cancelled = None
            while not reap.done():
                try:
                    await asyncio.shield(reap)
                except asyncio.CancelledError as error:
                    cancelled = error
            if cancelled is not None:
                raise cancelled
    return 0


async def run_parallel(jobs, environment, timeout=DEFAULT_TARGET_TIMEOUT_SECONDS):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    terminated_by = None

    def terminate(sig):
        nonlocal terminated_by
        if terminated_by is None:
            terminated_by = sig
            if not task.cancelling():
                task.cancel()

    handled_signals = []
    try:
        if os.name == "posix":
            for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
                if sig is not None and signal.getsignal(sig) is not signal.SIG_IGN:
                    loop.add_signal_handler(sig, terminate, sig)
                    handled_signals.append(sig)
        return await parallel_checks(jobs, environment, timeout=timeout)
    except asyncio.CancelledError:
        if terminated_by is not None:
            return 128 + terminated_by
        raise
    finally:
        for sig in handled_signals:
            loop.remove_signal_handler(sig)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harbor-only", action="store_true",
                        help="run the adapter API contract in the separate Harbor environment")
    parser.add_argument("--jobs", metavar="N",
                        help=f"run up to N checks at once (default: up to {DEFAULT_MAX_JOBS}, "
                             f"or {JOBS_ENV}; use 1 for serial discovery)")
    parser.add_argument("--timeout", metavar="SECONDS",
                        help=f"per-target timeout in seconds (default: {DEFAULT_TARGET_TIMEOUT_SECONDS:g}, "
                             f"or {TIMEOUT_ENV})")
    parser.add_argument("--_worker", nargs=2, type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args._worker:
        return run_worker(*args._worker)

    timeout_source = "--timeout" if args.timeout is not None else TIMEOUT_ENV
    timeout_setting = args.timeout if args.timeout is not None else os.environ.get(TIMEOUT_ENV)
    target_timeout = DEFAULT_TARGET_TIMEOUT_SECONDS
    if timeout_setting is not None:
        try:
            target_timeout = float(timeout_setting)
        except ValueError:
            parser.error(f"{timeout_source} must be a positive finite number")
        if not math.isfinite(target_timeout) or target_timeout <= 0:
            parser.error(f"{timeout_source} must be a positive finite number")

    if args.harbor_only:
        from harbor.environments.base import ExecResult  # noqa: F401
        print("Checking Harbor adapter contract", flush=True)
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(ROOT / "tests")
        try:
            return subprocess.run(
                [sys.executable, "-m", "unittest", "-k", "test_adapter_",
                 "test_command_harness.CommandHarnessTests"],
                cwd=ROOT, env=environment, timeout=target_timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            print(f"Harbor adapter contract check timed out after {target_timeout:g}s", file=sys.stderr)
            return 1

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    declared = set(project["project"]["dependencies"] + project["dependency-groups"]["gateway"])
    deployed = {line.strip() for line in (ROOT / "services/gateway/requirements.txt").read_text().splitlines()
                if line.strip() and not line.startswith("#")}
    if declared != deployed:
        parser.error("Gateway requirements and pyproject.toml must declare the same pinned dependencies.")

    job_source = "--jobs" if args.jobs is not None else JOBS_ENV
    job_setting = args.jobs if args.jobs is not None else os.environ.get(JOBS_ENV)
    jobs = min(DEFAULT_MAX_JOBS, os.cpu_count() or 1)
    if job_setting is not None:
        try:
            jobs = int(job_setting)
        except ValueError:
            parser.error(f"{job_source} must be a positive integer")
        if jobs < 1:
            parser.error(f"{job_source} must be a positive integer")

    # Replace unrelated PYTHONPATH entries in every test interpreter.
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(str(ROOT / path) for path in ("src", "services/gateway"))
    if jobs > 1:
        return asyncio.run(run_parallel(jobs, environment, timeout=target_timeout))

    for directory in SUITES:
        print(f"Checking {directory}", flush=True)
        suite_timeout = target_timeout * max(1, len(suite_targets(directory)))
        try:
            result = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", directory],
                cwd=ROOT, env=environment, timeout=suite_timeout,
            )
        except subprocess.TimeoutExpired:
            print(f"Check suite {directory} timed out after {suite_timeout:g}s", file=sys.stderr)
            return 1
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
