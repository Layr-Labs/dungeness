"""Cost reports use the intact evidence in retained run files."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_record_model import REPOSITORY_ROOT, load_module


class HarborCostTests(unittest.TestCase):
    def test_cost_lookup_skips_damaged_run_files(self):
        with patch.dict(sys.modules, litellm=Mock()):
            cost = load_module("harbor_cost", REPOSITORY_ROOT / "adapters/harbor/cost.py")
        cases = (
            (b"[]", "events.jsonl", b""),
            (b"{}", "events.jsonl", b'{"kind":"model.accounting","data":"\xc3'),
            (b"{}", "model-events.jsonl", b"[]\n"),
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
                with patch.object(cost, "REPO", root), redirect_stdout(io.StringIO()):
                    report = cost.report("prior")
                self.assertEqual(report["priced_requests"], 1)
                self.assertEqual(report["captured_usd"], 0.125)
