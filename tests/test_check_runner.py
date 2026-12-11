import asyncio
from contextlib import suppress
import errno
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch


REPO = Path(__file__).resolve().parents[1]
SUITES = ("tests", "services/gateway/tests", "tools/transcripts")
STARTUP_TIMEOUT = 15
PASS = """
    import unittest

    class Example(unittest.TestCase):
        def test_pass(self):
            pass
"""


class CheckRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.script = self.root / "script/check.py"
        self.script.parent.mkdir()
        shutil.copyfile(REPO / "script/check.py", self.script)
        (self.root / "pyproject.toml").write_text(
            '[project]\ndependencies = ["base==1"]\n'
            '[dependency-groups]\ngateway = ["gateway==2"]\n'
        )
        for suite in SUITES:
            (self.root / suite).mkdir(parents=True)
            self.module(suite, "test_same.py", PASS)
        self.requirements = self.root / "services/gateway/requirements.txt"
        self.requirements.write_text("# Pins\n\ngateway==2\nbase==1\n")
        self.env = dict(os.environ, PYTHONPATH=str(self.root / "unrelated"),
                        PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("DUNGENESS_CHECK_JOBS", None)

    def module(self, suite, name, source):
        (self.root / suite / name).write_text(dedent(source))

    def check(self, *args, merge=False, stdin=None):
        return subprocess.run(
            [sys.executable, str(self.script), *args], cwd=self.root, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge else subprocess.PIPE,
            input=stdin, text=True, timeout=2 * STARTUP_TIMEOUT,
        )

    def start_signal_runner(self, jobs, *, sighup="SIG_DFL"):
        launcher = dedent("""\
            import os
            import signal
            import sys

            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, getattr(signal, sys.argv[1]))
            os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
        """)
        return subprocess.Popen(
            [sys.executable, "-c", launcher, sighup, str(self.script), "--jobs", jobs],
            cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def test_discovery_isolation_and_cross_suite_parallelism(self):
        targets = [(SUITES[0], "test_a.py"), *((suite, "test_same.py") for suite in SUITES)]
        for index, (suite, name) in enumerate(targets):
            self.module(suite, name, PASS + f"""
    import os
    from pathlib import Path
    import sys
    import time

    assert os.environ["PYTHONPATH"].split(os.pathsep) == [
        str(Path.cwd() / "src"), str(Path.cwd() / "services/gateway")]
    assert "test_a" not in sys.modules or __name__ == "test_a"
    assert "test_same" not in sys.modules or __name__ == "test_same"
    assert os.environ.get("CHECK_TEST_OWNER") is None
    os.environ["CHECK_TEST_OWNER"] = str({index})
    Path("ready-{index}").write_text(str(os.getpid()))
    deadline = time.monotonic() + {STARTUP_TIMEOUT}
    while len(list(Path.cwd().glob("ready-*"))) < {len(targets)}:
        if time.monotonic() >= deadline:
            raise RuntimeError("other modules did not start concurrently")
        time.sleep(.01)
    print("target-{index}")
""")
        self.module(SUITES[0], "helper.py", 'raise AssertionError("not a test target")')
        result = self.check("--jobs", "4", merge=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stdout, r"(?s)target-0.*target-1.*target-2.*target-3")
        pids = {path.read_text() for path in self.root.glob("ready-*")}
        self.assertEqual(len(pids), len(targets))

    def test_output_matches_runtime_verifier_and_preserves_skips(self):
        self.module(SUITES[0], "test_skip.py", """
            import unittest

            class Skips(unittest.TestCase):
                @unittest.skip("fixture skip")
                def test_skip(self):
                    pass
        """)
        result = self.check("--jobs", "2", merge=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stdout, r"(?m)^Ran 2 tests in [\d.]+s$")
        self.assertRegex(result.stdout, r"(?m)^OK \(skipped=1\)$")
        self.assertEqual(result.stdout.count("\nOK\n"), 2)

        baseline = runpy.run_path(str(REPO / "script/verify-runtime.py"))["baseline"]
        mock_log = result.stdout + "Checking Harbor adapter contract\nRan 1 test in 0.000s\n\nOK\n"
        evidence = {"counts": {}}
        with patch.dict(baseline.__globals__, checked=Mock(return_value=mock_log),
                        route_check=Mock(side_effect=RuntimeError("parsed"))):
            with self.assertRaisesRegex(RuntimeError, "^parsed$"):
                baseline(evidence, None, None, {})
        self.assertEqual(evidence["counts"], {"unittest": 5, "unittest_skipped": 1})

    def test_failures_errors_and_tracebacks_match_serial(self):
        self.module(SUITES[0], "test_cases.py", """
            import unittest

            class Cases(unittest.TestCase):
                def test_fail(self):
                    for value in (1, 2):
                        with self.subTest(value=value):
                            self.fail("assertion detail")

                @unittest.expectedFailure
                def test_expected(self):
                    self.fail("expected detail")

                @unittest.expectedFailure
                def test_unexpected(self):
                    pass
        """)
        self.module(SUITES[0], "test_fixture.py", """
            import unittest

            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise ValueError("fixture detail")

                def test_never_run(self):
                    pass
        """)
        self.module(SUITES[0], "test_import.py", 'raise RuntimeError("import detail")')
        serial = self.check("--jobs", "1")
        parallel = self.check("--jobs", "2")
        self.assertEqual((serial.returncode, parallel.returncode), (1, 1))
        start = "=" * 70
        end = "\n" + "-" * 70 + "\nRan "
        serial_diagnostics = serial.stderr[serial.stderr.index(start):serial.stderr.index(end)]
        parallel_diagnostics = parallel.stderr[parallel.stderr.index(start):parallel.stderr.index(end)]
        self.assertEqual(parallel_diagnostics, serial_diagnostics)
        self.assertIn("Ran 5 tests in ", parallel.stderr)
        self.assertIn(
            "FAILED (failures=2, errors=2, expected failures=1, unexpected successes=1)",
            parallel.stderr,
        )

    def test_packages_and_load_tests_hooks_are_discovered_once(self):
        self.module(SUITES[0], "test_hook.py", PASS + """
    def load_tests(loader, tests, pattern):
        if pattern != "test*.py":
            raise ValueError("discovery pattern changed")
        return tests
""")
        flat = self.check("--jobs", "2", merge=True)
        self.assertEqual(flat.returncode, 0, flat.stdout)
        self.assertIn("Ran 2 tests in ", flat.stdout)

        package = self.root / SUITES[0] / "package"
        package.mkdir()
        (package / "__init__.py").write_text(dedent("""
            import unittest

            class FromHook(unittest.TestCase):
                def test_hook(self):
                    pass

            def load_tests(loader, tests, pattern):
                return tests
        """))
        (package / "test_nested.py").write_text('raise AssertionError("load_tests owns discovery")')
        result = self.check("--jobs", "2", merge=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Ran 3 tests in ", result.stdout)

    def test_worker_exits_without_a_result_fail_closed(self):
        for code in (0, 1, 7):
            with self.subTest(code=code):
                self.module(SUITES[0], "test_crash.py", f"import os\nos._exit({code})\n")
                result = self.check("--jobs", "2", merge=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("test_crash.py", result.stdout)
                self.assertRegex(result.stdout, rf"(?i)exit[^\n]*\b{code}\b")
                self.assertNotIn("Ran 1 test", result.stdout.split("Checking services/gateway/tests")[0])

    def test_worker_stdin_is_devnull(self):
        self.module(SUITES[0], "test_stdin.py", PASS + """
    try:
        input()
    except EOFError:
        pass
    else:
        raise AssertionError("worker inherited the runner's stdin")
""")
        result = self.check("--jobs", "2", stdin="parent input\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_worker_crash_preserves_sibling_traceback(self):
        self.module(SUITES[0], "test_crash.py", "import os\nos._exit(7)\n")
        self.module(SUITES[0], "test_failure.py", """
            import unittest

            class Failure(unittest.TestCase):
                def test_fail(self):
                    self.fail("sibling assertion detail")
        """)
        result = self.check("--jobs", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("test_crash.py exited with code 7", result.stderr)
        self.assertRegex(result.stderr, r"(?s)FAIL: test_fail .*Traceback .*AssertionError: sibling assertion detail")
        self.assertNotIn("Ran ", result.stderr)

    def test_worker_reports_reject_invalid_json_and_exit_status(self):
        read_report = runpy.run_path(str(REPO / "script/check.py"))["read_report"]
        report = self.root / "report.json"
        report.write_text("{")
        with self.assertRaises(ValueError):
            read_report(report, 0)
        report.write_text("{}")
        with self.assertRaisesRegex(ValueError, "invalid tests_run"):
            read_report(report, 0)
        report.write_text(
            '{"tests_run":1,"skipped":0,"expected_failures":0,"progress":".",'
            '"errors":[],"failures":[],"unexpected_successes":[]}'
        )
        with self.assertRaisesRegex(ValueError, "exit code"):
            read_report(report, 1)

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "requires SIGHUP")
    def test_inherited_ignored_sighup_preserves_output(self):
        self.module(SUITES[0], "test_same.py", f"""
            from pathlib import Path
            import sys
            import time
            import unittest

            class Example(unittest.TestCase):
                def test_output(self):
                    Path("ready").touch()
                    deadline = time.monotonic() + {STARTUP_TIMEOUT}
                    while not Path("release").exists():
                        self.assertLess(time.monotonic(), deadline, "runner was never released")
                        time.sleep(.01)
                    print("fixture stdout")
                    print("fixture stderr", file=sys.stderr)
        """)
        ready, release = self.root / "ready", self.root / "release"
        outputs = []
        for jobs in ("1", "2"):
            with self.start_signal_runner(jobs, sighup="SIG_IGN") as runner:
                try:
                    deadline = time.monotonic() + STARTUP_TIMEOUT
                    while not ready.exists():
                        self.assertIsNone(runner.poll())
                        self.assertLess(time.monotonic(), deadline, "worker never started")
                        time.sleep(.01)
                    runner.send_signal(signal.SIGHUP)
                    release.touch()
                    stdout, stderr = runner.communicate(timeout=STARTUP_TIMEOUT)
                    self.assertEqual(runner.returncode, 0, stderr)
                    self.assertIn("fixture stdout\n", stdout)
                    self.assertIn("fixture stderr\n", stderr)
                    stderr = re.sub(r"(?m)^(Ran \d+ tests? in )\d+\.\d+s$", r"\g<1>0s", stderr)
                    outputs.append((stdout, stderr))
                finally:
                    if runner.poll() is None:
                        release.touch()
                        runner.kill()
                        runner.wait()
            ready.unlink()
            release.unlink()
        self.assertEqual(outputs[0], outputs[1])

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_signals_stop_workers_and_their_children(self):
        self.module(SUITES[0], "test_block.py", f"""
            import os
            from pathlib import Path
            import subprocess
            import sys
            import time

            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep({3 * STARTUP_TIMEOUT})"])
            Path("pids.tmp").write_text(f"{{os.getpid()}} {{child.pid}}")
            Path("pids.tmp").rename("worker-pids")
            time.sleep({3 * STARTUP_TIMEOUT})
        """)
        self.module(SUITES[1], "test_same.py", f"""
            import os
            from pathlib import Path
            import time

            Path("gateway.tmp").write_text(str(os.getpid()))
            Path("gateway.tmp").rename("gateway-pid")
            time.sleep({3 * STARTUP_TIMEOUT})
        """)
        markers = [self.root / name for name in ("worker-pids", "gateway-pid")]
        signals = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            signals.append(signal.SIGHUP)
        for sig in signals:
            with self.subTest(signal=sig), self.start_signal_runner("2") as runner:
                pids = []
                try:
                    deadline = time.monotonic() + STARTUP_TIMEOUT
                    while not all(marker.exists() for marker in markers):
                        self.assertIsNone(runner.poll())
                        self.assertLess(time.monotonic(), deadline, "worker never started")
                        time.sleep(.01)
                    pids = [int(pid) for marker in markers for pid in marker.read_text().split()]
                    runner.send_signal(sig)
                    _, errors = runner.communicate(timeout=STARTUP_TIMEOUT)
                    self.assertEqual(runner.returncode, 128 + sig, errors)
                    self.assertIn(
                        "Unfinished check targets: tests/test_block.py, "
                        "services/gateway/tests/test_same.py, tools/transcripts/test_same.py",
                        errors,
                    )
                    while pids:
                        pid = pids[-1]
                        deadline = time.monotonic() + STARTUP_TIMEOUT
                        while True:
                            try:
                                os.kill(pid, 0)
                            except ProcessLookupError:
                                break
                            status = subprocess.run(
                                ["ps", "-p", str(pid), "-o", "stat="],
                                capture_output=True, text=True, check=False,
                            )
                            if status.returncode == 0 and status.stdout.strip().startswith("Z"):
                                break
                            self.assertLess(time.monotonic(), deadline, f"process {pid} survived")
                            time.sleep(.01)
                        pids.pop()
                finally:
                    if runner.poll() is None:
                        runner.kill()
                        runner.wait()
                    for pid in pids:
                        with suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
                    for marker in markers:
                        marker.unlink(missing_ok=True)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_killpg_permission_error_falls_back_and_reaps_worker(self):
        run_target = runpy.run_path(str(self.script))["run_target"]
        process = Mock(pid=123, returncode=None, wait=AsyncMock())

        async def cancel_worker():
            waiting = asyncio.Event()

            async def wait():
                if not waiting.is_set():
                    waiting.set()
                    await asyncio.Future()
                process.returncode = -signal.SIGKILL
                return process.returncode

            process.wait.side_effect = wait
            with (
                patch("asyncio.create_subprocess_exec", return_value=process),
                patch("os.killpg", side_effect=PermissionError(errno.EPERM, "Operation not permitted")) as killpg,
            ):
                task = asyncio.create_task(run_target(
                    Path("tests/test_same.py"), self.root / "report.json", self.env, asyncio.Semaphore(1),
                ))
                await asyncio.wait_for(waiting.wait(), timeout=STARTUP_TIMEOUT)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            killpg.assert_called_once_with(process.pid, signal.SIGKILL)

        asyncio.run(cancel_worker())
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.await_count, 2)
        self.assertEqual(process.returncode, -signal.SIGKILL)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_signals_during_cleanup_reap_worker(self):
        for first, during_cleanup in (
            (signal.SIGTERM, (signal.SIGTERM,)),
            (signal.SIGINT, (signal.SIGTERM,)),
            (signal.SIGTERM, (signal.SIGINT,)),
            (None, (signal.SIGINT, signal.SIGINT)),
        ):
            with self.subTest(first=first, during_cleanup=during_cleanup):
                self.assert_signals_during_cleanup(first, during_cleanup)

    def assert_signals_during_cleanup(self, first, during_cleanup):
        self.module(SUITES[1], "test_block.py", f"""
            import os
            from pathlib import Path
            import time

            Path("worker.tmp").write_text(str(os.getpid()))
            Path("worker.tmp").rename("worker-pid")
            time.sleep({3 * STARTUP_TIMEOUT})
        """)
        if first is None:
            self.module(SUITES[0], "test_same.py", f"""
                from pathlib import Path
                import time
                import unittest

                class Failure(unittest.TestCase):
                    def test_fail_after_worker_starts(self):
                        deadline = time.monotonic() + {STARTUP_TIMEOUT}
                        while not Path("worker-pid").exists():
                            self.assertLess(time.monotonic(), deadline, "worker never started")
                            time.sleep(.01)
                        self.fail("fixture failure")
            """)
        source = (REPO / "script/check.py").read_text()
        kill_group = "os.killpg(process.pid, signal.SIGKILL)"
        self.assertEqual(source.count(kill_group), 1)
        line = next(line for line in source.splitlines() if line.strip() == kill_group)
        indent = line[:len(line) - len(line.lstrip())]
        registration = "loop.add_signal_handler(sig, terminate, sig)"
        self.assertEqual(source.count(registration), 1)
        source = source.replace(
            registration,
            "loop.add_signal_handler(sig, lambda sig=sig: (terminate(sig), signal_seen.set()))",
        )
        source = source.replace("import asyncio\n", "import asyncio\nsignal_seen = asyncio.Event()\n")
        raise_signals = [
            f"{indent}    signal.raise_signal(signal.{sig.name})" for sig in during_cleanup
        ]
        self.script.write_text(source.replace(line, "\n".join([
            f'{indent}if target.name == "test_block.py":',
            f"{indent}    signal_seen.clear()",
            *raise_signals,
            f"{indent}    await signal_seen.wait()",
            line,
        ])))
        marker = self.root / "worker-pid"
        with self.start_signal_runner("2") as runner:
            try:
                deadline = time.monotonic() + STARTUP_TIMEOUT
                while not marker.exists():
                    self.assertIsNone(runner.poll())
                    self.assertLess(time.monotonic(), deadline, "worker never started")
                    time.sleep(.01)
                pgid = int(marker.read_text())
                if first is not None:
                    runner.send_signal(first)
                _, errors = runner.communicate(timeout=STARTUP_TIMEOUT)
                self.assertEqual(runner.returncode, 128 + (first or during_cleanup[0]), errors)
                if first is None:
                    self.assertIn("FAILED (failures=1)", errors)
                self.assertNotIn("CancelledError", errors)
                with self.assertRaises(ProcessLookupError):
                    os.killpg(pgid, 0)
            finally:
                if runner.poll() is None:
                    runner.kill()
                    runner.wait()
                if marker.exists():
                    with suppress(ProcessLookupError):
                        os.killpg(int(marker.read_text()), signal.SIGKILL)
                    marker.unlink()

    def test_jobs_one_uses_legacy_serial_discovery(self):
        self.module(SUITES[0], "test_b.py", PASS + """
    import os
    os.environ["CHECK_TEST_OWNER"] = "core"
""")
        self.module(SUITES[0], "test_same.py", PASS + """
    import os

    class SharedInterpreter(unittest.TestCase):
        def test_import(self):
            self.assertEqual(os.environ.get("CHECK_TEST_OWNER"), "core")
""")
        self.env["DUNGENESS_CHECK_JOBS"] = "1"
        result = self.check(merge=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Ran 3 tests in ", result.stdout)
        self.module(SUITES[0], "test_same.py", 'raise RuntimeError("bad")')
        result = self.check("--jobs", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "Checking tests\n")

    def test_job_count_validation_and_cli_precedence(self):
        for invalid in ("0", "-1", "many"):
            with self.subTest(invalid=invalid):
                result = self.check("--jobs", invalid)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--jobs", result.stderr)
        self.env["DUNGENESS_CHECK_JOBS"] = "invalid"
        result = self.check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("DUNGENESS_CHECK_JOBS", result.stderr)
        result = self.check("--jobs", "1")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dependency_mismatch_fails_before_discovery(self):
        self.requirements.write_text("base==1\ngateway==3\n")
        result = self.check("--jobs", "2")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.endswith(
            "check.py: error: Gateway requirements and pyproject.toml must declare "
            "the same pinned dependencies.\n"
        ), result.stderr)

    def test_timeout_validation_and_env_precedence(self):
        for invalid in ("0", "-1", "nan", "inf", "soon"):
            with self.subTest(invalid=invalid):
                result = self.check("--timeout", invalid)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--timeout", result.stderr)
        self.env["DUNGENESS_CHECK_TIMEOUT_SECONDS"] = "invalid"
        result = self.check()
        self.assertEqual(result.returncode, 2)
        self.assertIn("DUNGENESS_CHECK_TIMEOUT_SECONDS", result.stderr)
        result = self.check("--timeout", "10", "--jobs", "1")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_worker_timeout_kills_process_group_and_fails_closed(self):
        self.module(SUITES[0], "test_hang.py", f"""
            import os
            from pathlib import Path
            import subprocess
            import sys
            import time
            import unittest

            class Hang(unittest.TestCase):
                def test_hang(self):
                    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep({3 * STARTUP_TIMEOUT})"])
                    Path("hang.tmp").write_text(f"{{os.getpid()}} {{child.pid}}")
                    Path("hang.tmp").rename("hang-pids")
                    time.sleep({3 * STARTUP_TIMEOUT})
        """)
        result = self.check("--jobs", "2", "--timeout", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("tests/test_hang.py timed out after 1s", result.stderr)
        marker = self.root / "hang-pids"
        if marker.exists():
            for raw_pid in marker.read_text().split():
                pid = int(raw_pid)
                deadline = time.monotonic() + STARTUP_TIMEOUT
                while True:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    status = subprocess.run(
                        ["ps", "-p", str(pid), "-o", "stat="],
                        capture_output=True, text=True, check=False,
                    )
                    if status.returncode == 0 and status.stdout.strip().startswith("Z"):
                        break
                    self.assertLess(time.monotonic(), deadline, f"timed-out process {pid} survived")
                    time.sleep(.01)
