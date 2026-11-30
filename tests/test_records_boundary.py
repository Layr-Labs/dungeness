"""Record storage works without importing execution or assuming a checkout root."""
from contextlib import redirect_stderr
import io
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from dungeness import records


class RecordsBoundaryTests(unittest.TestCase):
    def test_legacy_directory_matches_with_damaged_record(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "prior"
            legacy.mkdir()
            (legacy / "record.json").write_text("[]")

            self.assertEqual(records.find_run_directory(root, "prior"), legacy)

    def test_strict_legacy_lookup_rejects_damaged_record_before_namespaced_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy_record = root / "prior/record.json"
            legacy_record.parent.mkdir()
            legacy_record.write_text("[]")
            records.write_json(root / "team/prior/record.json", {"data": {"run_id": "prior"}})

            with self.assertRaises(ValueError) as caught:
                records.find_run_directory(root, "prior", reject_damaged_record=True)
            self.assertEqual(str(caught.exception), f"run record could not be read: {legacy_record}")

    def test_strict_lookup_rejects_damaged_namespaced_record_next_to_valid_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "team-a/prior"
            records.write_json(valid / "record.json", {"data": {"run_id": "prior"}})
            damaged = root / "team-b/prior/record.json"
            damaged.parent.mkdir(parents=True)
            damaged.write_text("[]")

            self.assertEqual(records.find_run_directory(root, "prior"), valid)
            with self.assertRaises(ValueError) as caught:
                records.find_run_directory(root, "prior", reject_damaged_record=True)
            self.assertEqual(str(caught.exception), f"run record could not be read: {damaged}")

    def test_strict_lookup_reports_damaged_candidates_in_sorted_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "team-a/prior/record.json"
            second = root / "team-z/prior/record.json"
            for path in (second, first):
                path.parent.mkdir(parents=True)
                path.write_text("[]")

            with patch.object(Path, "rglob", return_value=iter((second, first))):
                with self.assertRaises(ValueError) as caught:
                    records.find_run_directory(root, "prior", reject_damaged_record=True)
            self.assertEqual(str(caught.exception), f"run record could not be read: {first}")

    def test_unexpected_enrichment_error_writes_terminal_record_and_propagates(self):
        cases = (
            ("completed", "usage", None, "failed", "The run could not be finalized."),
            ("completed", "execution", None, "failed", "The run could not be finalized."),
            ("cancelled", "usage", "interrupted", "cancelled", "interrupted"),
        )
        for status, stage, error, expected_status, expected_error in cases:
            with self.subTest(status=status, stage=stage), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "record.json"
                records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
                records.write_json(path.parent / "harbor/trial/result.json", {"stats": {}})
                exception = RuntimeError("unexpected enrichment error")
                outcome = Mock(side_effect=exception if stage == "execution" else None)
                with patch.object(records, "_enrich_usage", side_effect=exception if stage == "usage" else None):
                    with self.assertRaises(RuntimeError) as caught:
                        records.finalize_run_record(path, status=status, error=error, execution_outcome=outcome)
                self.assertIs(caught.exception, exception)
                result = records.read_json(path)
                self.assertEqual(result["data"]["status"], expected_status)
                self.assertEqual(result["data"]["error"], expected_error)
                self.assertEqual(result["published_at"], result["data"]["finished_at"])

    def test_jsonl_prefilter_skips_unrelated_lines_before_decoding(self):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events.jsonl"
            valid = '{"kind":"evaluation.completed"}'
            events.write_bytes(b'{"kind":"other"}\n{"message":"\xc3\n' + valid.encode() + b"\n")
            warning = Mock()
            with patch.object(records.json, "loads", wraps=json.loads) as decode:
                rows = list(records.iter_jsonl(
                    events, contains=(b"web.accounting", b"evaluation.completed"), on_damage=warning,
                ))
            self.assertEqual(rows, [({"kind": "evaluation.completed"}, valid)])
            decode.assert_called_once_with(valid + "\n")
            warning.assert_not_called()

    def test_jsonl_decodes_unterminated_line_even_without_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events.jsonl"
            cases = (
                (b'{"kind":"evalu', [], [call(events)]),
                (b'{"kind":"other"}', [], []),
                (b'{"kind":"evaluation.completed"}',
                 [({"kind": "evaluation.completed"}, '{"kind":"evaluation.completed"}')], []),
                (b"   ", [], [call(events)]),
            )
            for contents, expected_rows, expected_warnings in cases:
                with self.subTest(contents=contents):
                    events.write_bytes(contents)
                    warning = Mock()
                    rows = list(records.iter_jsonl(events, contains=(b"evaluation.completed",), on_damage=warning))
                    self.assertEqual(rows, expected_rows)
                    self.assertEqual(warning.call_args_list, expected_warnings)

    def test_damaged_harbor_result_preserves_terminal_status_and_score(self):
        cases = (
            (b'{"stats":', "cancelled", "cancelled", "interrupted"),
            (b'{"stats":', "completed", "failed", None),
            (b"[]", "completed", "failed", None),
            (b'{"stats":"\xc3', "completed", "failed", None),
        )
        for contents, status, expected, error in cases:
            with self.subTest(contents=contents, status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "record.json"
                records.write_json(path, {
                    "data": {"run_id": "trial", "status": "running", "metric": {"name": "accuracy"}},
                })
                result_path = root / "harbor/trial/result.json"
                result_path.parent.mkdir(parents=True)
                result_path.write_bytes(contents)
                events = root / "usage/events.jsonl"
                events.parent.mkdir()
                event = {"source": "evaluator", "kind": "evaluation.completed", "data": {"best_score": 42}}
                events.write_bytes(json.dumps(event).encode() + b'\n{"kind":"evaluation.completed","message":"\xc3')

                stderr = io.StringIO()
                outcome = Mock()
                with redirect_stderr(stderr):
                    records.finalize_run_record(path, status=status, error=error, execution_outcome=outcome)
                result = records.read_json(path)["data"]
                self.assertEqual(result["status"], expected)
                self.assertIn("finished_at", result)
                self.assertEqual(result["metrics"], {"accuracy": 42})
                self.assertEqual(result["error"], error or "The execution result could not be read.")
                self.assertIn(str(result_path), stderr.getvalue())
                self.assertIn(str(events), stderr.getvalue())
                outcome.assert_not_called()

    def test_damaged_auxiliary_summary_does_not_prevent_finalization(self):
        cases = (
            ("summary.json", b"[]"),
            ("eval-summary.json", b'{"best_score":'),
            ("research-state-summary.json", b"\xc3"),
        )
        for filename, contents in cases:
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "record.json"
                records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
                summary = root / "usage" / filename
                summary.parent.mkdir()
                summary.write_bytes(contents)
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    records.finalize_run_record(path, status="completed", execution_outcome=Mock())
                self.assertEqual(records.read_json(path)["data"]["status"], "completed")
                self.assertIn(str(summary), stderr.getvalue())

    def test_broken_stderr_preserves_completed_status_and_score(self):
        from dungeness.execution.harbor import harbor_result_outcome

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "record.json"
            records.write_json(path, {
                "data": {"run_id": "trial", "status": "running", "metric": {"name": "accuracy"}},
            })
            records.write_json(root / "harbor/trial/result.json", {"stats": {"n_completed_trials": 1}})
            usage = root / "usage"
            usage.mkdir()
            (usage / "summary.json").write_text('{"usage":')
            event = {"source": "evaluator", "kind": "evaluation.completed", "data": {"best_score": 42}}
            (usage / "events.jsonl").write_text(json.dumps(event) + "\n")

            with redirect_stderr(Mock(write=Mock(side_effect=BrokenPipeError))):
                records.finalize_run_record(path, status="completed", execution_outcome=harbor_result_outcome)

            data = records.read_json(path)["data"]
            self.assertEqual(data["status"], "completed")
            self.assertEqual(data["metrics"], {"accuracy": 42})

    def test_completed_harbor_run_fails_with_missing_or_invalid_stats(self):
        from dungeness.execution.harbor import harbor_result_outcome

        for payload in ({}, {"stats": "x"}):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "record.json"
                records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
                result_path = path.parent / "harbor/trial/result.json"
                records.write_json(result_path, payload)
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    records.finalize_run_record(path, status="completed", execution_outcome=harbor_result_outcome)
                data = records.read_json(path)["data"]
                self.assertEqual(data["status"], "failed")
                self.assertEqual(data["error"], "The execution result could not be read.")
                self.assertEqual(data["execution"], payload)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(harbor_result_outcome(payload), ("failed", data["error"]))

    def test_cancelled_run_keeps_partial_harbor_execution_fields(self):
        from dungeness.execution.harbor import harbor_result_outcome

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
            result = {"id": "j", "started_at": "t"}
            records.write_json(path.parent / "harbor/trial/result.json", result)
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                records.finalize_run_record(path, status="cancelled", execution_outcome=harbor_result_outcome)
            data = records.read_json(path)["data"]
            self.assertEqual(data["status"], "cancelled")
            self.assertEqual(data["execution"], result)
            self.assertEqual(stderr.getvalue(), "")

    def test_outcome_exceptions_propagate_after_failed_terminal_write(self):
        for exception in (ValueError("unexpected outcome error"), KeyboardInterrupt()):
            with self.subTest(exception=type(exception).__name__), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "record.json"
                records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
                records.write_json(path.parent / "harbor/trial/result.json", {"stats": {}})
                with self.assertRaises(type(exception)) as caught:
                    records.finalize_run_record(
                        path, status="completed", execution_outcome=Mock(side_effect=exception),
                    )
                self.assertIs(caught.exception, exception)
                data = records.read_json(path)["data"]
                self.assertEqual(data["status"], "failed")
                self.assertTrue(data["finished_at"])
                self.assertEqual(data["execution"], {"stats": {}})

    def test_terminal_write_oserror_preserves_original_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
            records.write_json(path.parent / "harbor/trial/result.json", {"stats": {}})
            interrupt = KeyboardInterrupt()
            stderr = io.StringIO()
            with patch.object(records, "write_json", side_effect=OSError("write failed")) as write, redirect_stderr(stderr):
                with self.assertRaises(KeyboardInterrupt) as caught:
                    records.finalize_run_record(
                        path, status="completed", execution_outcome=Mock(side_effect=interrupt),
                    )
            self.assertIs(caught.exception, interrupt)
            write.assert_called_once()
            self.assertEqual(stderr.getvalue().splitlines(), [
                f">> warning: could not write terminal run record {path}: write failed",
            ])

    def test_terminal_write_interrupt_propagates_after_enrichment_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            records.write_json(path, {"data": {"run_id": "trial", "status": "running"}})
            records.write_json(path.parent / "harbor/trial/result.json", {"stats": {}})
            interrupt = KeyboardInterrupt()
            with patch.object(records, "write_json", side_effect=interrupt), redirect_stderr(io.StringIO()):
                with self.assertRaises(BaseException) as caught:
                    records.finalize_run_record(
                        path, status="completed", execution_outcome=Mock(side_effect=ValueError("outcome failed")),
                    )
            self.assertIs(caught.exception, interrupt)

    def test_damaged_event_line_does_not_hide_completed_evaluations_or_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "record.json"
            records.write_json(path, {
                "data": {"run_id": "trial", "status": "running",
                         "metric": {"name": "accuracy", "direction": "maximize"}},
            })
            usage = root / "usage"
            usage.mkdir()
            event = {
                "source": "evaluator", "kind": "evaluation.completed",
                "data": {"status": "ok", "score": 42, "best_score": 42,
                         "submissions_used": 1, "candidate_sha256": "a" * 64},
            }
            valid = json.dumps(event).encode() + b"\n"
            damaged = b'{"kind":"evaluation.completed","data":{"message":"\xe2\x82'
            # UTF-8 writes can end mid-character. A malformed earlier line
            # must not prevent reading later complete events either.
            for contents in (valid + damaged, damaged + b"\n" + valid):
                with self.subTest(contents=contents):
                    events = usage / "events.jsonl"
                    events.write_bytes(contents)
                    records.finalize_run_record(
                        path, status="cancelled", error="interrupted",
                        execution_outcome=Mock(),
                    )
                    result = records.read_json(path)["data"]
                    self.assertEqual(result["status"], "cancelled")
                    self.assertEqual(result["error"], "interrupted")
                    self.assertEqual(result["evaluation"]["best_score"], 42)
                    self.assertEqual(result["metrics"], {"accuracy": 42})
                    self.assertNotIn("usage", result)
                    self.assertEqual(events.read_bytes(), contents)

    def test_import_has_no_execution_dependencies_or_filesystem_side_effects(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-c", """
import sys
from dungeness import records
assert not any(name.startswith(('dungeness.execution', 'dungeness.compiler',
                                'gateway', 'harbor', 'yaml'))
               for name in sys.modules)
"""], cwd=directory, capture_output=True, text=True,
                env={"PATH": os.defpath, "PYTHONPATH": str(ROOT / "src"),
                     "PYTHONDONTWRITEBYTECODE": "1"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_explicit_storage_root_and_result_interpreter_preserve_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rendered = root / "rendered"
            records.write_json(rendered / "resolved-run.json", {
                "namespace": "users/example", "type": "run", "id": "trial",
                "data": {"run_id": "trial", "configuration": {}},
            })
            launcher = {"harbor_version": "synthetic", "keep_images": False}
            provenance = {"available": True, "dirty": False, "commit": "a" * 40}
            path = records.start_run_record(
                rendered, "trial", runs_root=root / "evidence",
                repository=provenance, launcher=launcher,
            )
            self.assertEqual(path, root / "evidence/users/example/trial/record.json")
            started = records.read_json(path)
            self.assertEqual(started["data"]["status"], "running")
            self.assertEqual(started["data"]["configuration"], {
                "repository": provenance, "launcher": launcher,
            })
            result = {"id": "synthetic-execution", "stats": {}}
            records.write_json(path.parent / "harbor/trial/result.json", result)
            outcome = Mock(return_value=("failed", "verification failed"))
            records.finalize_run_record(path, status="completed", execution_outcome=outcome)
            outcome.assert_called_once_with(result)
            finished = records.read_json(path)
            self.assertEqual(finished["data"]["status"], "failed")
            self.assertEqual(finished["data"]["error"], "verification failed")
            self.assertEqual(finished["data"]["execution"], result)
            self.assertEqual(finished["created_at"], started["created_at"])
            self.assertEqual(finished["published_at"], finished["data"]["finished_at"])
            self.assertEqual(list(path.parent.glob(".*.tmp")), [])

            outcome.reset_mock()
            records.finalize_run_record(
                path, status="cancelled", error="interrupted", execution_outcome=outcome,
            )
            outcome.assert_not_called()
            self.assertEqual(records.read_json(path)["data"]["status"], "cancelled")
            self.assertEqual(records.read_json(path)["data"]["error"], "interrupted")


if __name__ == "__main__":
    unittest.main()
