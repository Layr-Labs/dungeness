"""Cost reports use the intact evidence in retained run files."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_record_model import REPOSITORY_ROOT, load_module


class HarborCostTests(unittest.TestCase):
    def test_cost_lookup_warns_about_damaged_legacy_record(self):
        with patch.dict(sys.modules, litellm=Mock()):
            cost = load_module("harbor_cost", REPOSITORY_ROOT / "adapters/harbor/cost.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = root / "runs/prior/record.json"
            record.parent.mkdir(parents=True)
            record.write_text("[]")
            stderr = io.StringIO()
            with patch.object(cost, "REPO", root), redirect_stderr(stderr):
                self.assertEqual(cost.find_run_directory("prior"), record.parent)
            self.assertEqual(stderr.getvalue().splitlines(), [f">> warning: skipped damaged run data in {record}"])

    def test_cost_lookup_skips_damaged_run_files_and_warns_once_per_log(self):
        with patch.dict(sys.modules, litellm=Mock()):
            cost = load_module("harbor_cost", REPOSITORY_ROOT / "adapters/harbor/cost.py")
        cases = (
            (b"[]", "events.jsonl", b""),
            (b"{}", "events.jsonl", b'{"kind":"model.accounting","data":"\xc3\n' * 2),
            (b"{}", "model-events.jsonl", b"[]\n" * 2),
        )
        for record_contents, filename, extra_event in cases:
            with self.subTest(record_contents=record_contents, filename=filename), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                run = root / "runs/team/prior"
                usage = run / "usage"
                usage.mkdir(parents=True)
                (run / "record.json").write_text('{"data":{"run_id":"prior"}}')
                stray = root / "runs/team/stray/record.json"
                stray.parent.mkdir()
                stray.write_bytes(record_contents)
                event = b'{"total_tokens":10,"normalized_usd":0.125}'
                if filename == "events.jsonl":
                    event = b'{"kind":"model.accounting","data":' + event + b'}'
                (usage / filename).write_bytes(event + b"\n" + extra_event)
                stderr = io.StringIO()
                with patch.object(cost, "REPO", root), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    report = cost.report("prior")
                self.assertEqual(report["priced_requests"], 1)
                self.assertEqual(report["captured_usd"], 0.125)
                expected = [f">> warning: skipped damaged run data in {usage / filename}"] if extra_event else []
                self.assertEqual(stderr.getvalue().splitlines(), expected)
