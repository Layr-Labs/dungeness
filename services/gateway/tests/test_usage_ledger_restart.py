"""A replacement gateway on the same usage directory keeps the run's spend ledger."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gateway_usage import BudgetExceeded, UsageLedger

RUN = "restart-test"
ENV = {
    "MAX_SEARCHES": "1", "MAX_FETCHES": "1", "MAX_MODEL_REQUESTS": "10", "MAX_MODEL_TOKENS": "100",
    "MAX_MODEL_USD": "2", "DUNGENESS_MAX_PARALLEL_REQUESTS": "3", "DUNGENESS_REQUEST_RESERVATION_USD": "1",
}
USAGE_KEYS = {
    "searches", "fetches", "model_requests", "model_tokens", "model_usd", "normalized_usd",
    "budget_usd", "billed_usd", "accounting_method", "model_accounting_state",
}


class UsageLedgerRestartTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, ENV)
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.summary = self.root / "summary.json"
        self.journal = self.root / "events.jsonl"

    def ledger(self):
        return UsageLedger(RUN, self.root)

    def usage(self):
        return json.loads(self.summary.read_text())["usage"]

    def events(self):
        return [json.loads(line) for line in self.journal.read_text().splitlines()]

    def journaled_debits(self):
        return sum(event["data"]["budget_usd"] for event in self.events() if event["kind"] == "model.accounting")

    def settle(self, ledger, request_id, usd=1.0, *, journal=True, finish=True, receipt=True):
        """Mirror the gateway finalizer: summary debit, accounting event, then release."""
        ledger.add_model_usage(billed_tokens=10, normalized_usd=usd or 0, billed_usd=usd, budget_usd=usd)
        if journal:
            ledger.record("model", {
                "request_id": request_id, "billed_tokens": 10, "normalized_usd": usd or 0, "billed_usd": usd,
                "budget_usd": usd, "accounting_method": "gateway" if receipt else "unavailable"})
        if finish:
            ledger.finish_model(request_id, accounted=receipt and usd is not None)

    def assert_rejects(self, ledger, code, **reservation):
        with self.assertRaises(BudgetExceeded) as caught:
            ledger.admit_model("blocked", **reservation)
        self.assertEqual(caught.exception.code, code)

    def test_budget_cap_survives_restart(self):
        ledger = self.ledger()
        for request_id in ("first", "second"):
            ledger.admit_model(request_id)
            self.settle(ledger, request_id)
        self.assert_rejects(ledger, "model_budget_exhausted")
        before = self.journal.read_bytes()

        replaced = self.ledger()

        self.assertEqual(self.journal.read_bytes(), before)
        usage = self.usage()
        self.assertEqual(set(usage), USAGE_KEYS)
        self.assertEqual(set(json.loads(self.summary.read_text())), {"run_id", "usage", "evaluation", "reservations"})
        self.assertEqual(
            (usage["budget_usd"], usage["normalized_usd"], usage["billed_usd"], usage["model_requests"],
             usage["model_tokens"], usage["model_accounting_state"]),
            (2, 2, 2, 2, 20, "settled"))
        self.assert_rejects(replaced, "model_budget_exhausted")
        with self.assertRaises(BudgetExceeded):
            replaced.reserve("model_requests")
        self.assertEqual(self.journaled_debits(), 2)

    def test_debit_written_before_its_event_survives_restart(self):
        ledger = self.ledger()
        ledger.admit_model("journaled")
        self.settle(ledger, "journaled")
        ledger.admit_model("unjournaled")
        self.settle(ledger, "unjournaled", journal=False, finish=False)
        self.assertEqual(self.journaled_debits(), 1)

        replaced = self.ledger()

        self.assertEqual(self.usage()["budget_usd"], 2)
        self.assert_rejects(replaced, "model_budget_exhausted")

    def test_events_rebuild_a_missing_or_stale_summary(self):
        ledger = self.ledger()
        stale = self.summary.read_bytes()
        for request_id in ("first", "second"):
            ledger.admit_model(request_id)
            self.settle(ledger, request_id)
        for label, restore in (("missing", self.summary.unlink), ("stale", lambda: self.summary.write_bytes(stale))):
            with self.subTest(label):
                restore()
                replaced = self.ledger()
                usage = self.usage()
                self.assertEqual(
                    (usage["budget_usd"], usage["normalized_usd"], usage["billed_usd"],
                     usage["model_requests"], usage["model_tokens"]),
                    (2, 2, 2, 2, 20))
                self.assert_rejects(replaced, "model_budget_exhausted")

    def test_events_latch_incomplete_accounting_without_a_summary(self):
        for label, receipt in (("null budget_usd", {"usd": None}), ("missing receipt", {"usd": 0.0, "receipt": False})):
            with self.subTest(label):
                ledger = self.ledger()
                ledger.admit_model("lost")
                self.settle(ledger, "lost", finish=False, **receipt)
                self.summary.unlink()

                replaced = self.ledger()

                self.assertTrue(replaced.model_accounting_incomplete)
                self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
                self.assert_rejects(replaced, "model_accounting_incomplete")
                self.summary.unlink()
                self.journal.unlink()

    def test_both_incomplete_latches_survive_restart(self):
        def missing_budget(ledger):
            ledger.add_model_usage(billed_tokens=10, normalized_usd=0.5, billed_usd=None, budget_usd=None)

        def missing_receipt(ledger):
            ledger.finish_model("lost", accounted=False)

        for latch in (missing_budget, missing_receipt):
            with self.subTest(latch.__name__):
                ledger = self.ledger()
                ledger.admit_model("lost")
                latch(ledger)
                self.assert_rejects(ledger, "model_accounting_incomplete")

                replaced = self.ledger()

                self.assertTrue(replaced.model_accounting_incomplete)
                self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
                self.assert_rejects(replaced, "model_accounting_incomplete")
                with self.assertRaises(BudgetExceeded) as caught:
                    replaced.reserve("model_requests")
                self.assertEqual(caught.exception.code, "model_accounting_incomplete")
                self.summary.unlink()

    def test_active_reservations_survive_restart(self):
        for holds in (1, 2):
            with self.subTest(holds=holds):
                ledger = self.ledger()
                for index in range(holds):
                    ledger.admit_model(f"active-{index}", tokens=40)
                usd, tokens = dict(ledger.model_inflight), dict(ledger.model_token_inflight)

                self.ledger()
                replaced = self.ledger()

                self.assertEqual((replaced.model_inflight, replaced.model_token_inflight), (usd, tokens))
                self.assertEqual(self.usage()["model_accounting_state"], "pending")
                self.assertEqual(replaced.available_model_usd(), 2 - holds)
                if holds == 1:
                    self.assert_rejects(replaced, "model_reservation_exceeds_remaining_budget", usd=1.5)
                    self.assert_rejects(replaced, "model_token_reservation_rejected", tokens=70, usd=0.5)
                else:
                    self.assert_rejects(replaced, "model_credits_reserved")
                self.summary.unlink()

    def test_duplicate_of_a_recovered_reservation_is_rejected(self):
        self.ledger().admit_model("active")
        with self.assertRaises(BudgetExceeded) as caught:
            self.ledger().admit_model("active")
        self.assertEqual(caught.exception.code, "duplicate_active_request")

    def test_damaged_or_foreign_records_stop_the_gateway(self):
        ledger = self.ledger()
        ledger.admit_model("first")
        self.settle(ledger, "first")
        summary, journal = self.summary.read_text(), self.journal.read_text()
        document = json.loads(summary)
        event = json.loads(journal.splitlines()[0])

        def with_usage(**fields):
            return json.dumps({**document, "usage": {**document["usage"], **fields}})

        damaged = {
            "summary is not JSON": (self.summary, summary[:-5]),
            "summary is not an object": (self.summary, "[]"),
            "summary from another run": (self.summary, json.dumps({**document, "run_id": "other"})),
            "summary without usage": (self.summary, json.dumps({"run_id": RUN})),
            "summary with negative spend": (self.summary, with_usage(budget_usd=-1)),
            "summary with non-finite spend": (self.summary, with_usage(normalized_usd=float("nan"))),
            "summary with a fractional count": (self.summary, with_usage(model_requests=1.5)),
            "summary with an unknown state": (self.summary, with_usage(model_accounting_state="fine")),
            "summary with a damaged reservation": (
                self.summary, json.dumps({**document, "reservations": {"active": {"usd": "1", "tokens": 0}}})),
            "event line is not JSON": (self.journal, journal + '{"run_id": "restart-te'),
            "event line is blank": (self.journal, journal + "\n"),
            "event from another run": (self.journal, journal + json.dumps({**event, "run_id": "other"}) + "\n"),
            "event without data": (self.journal, journal + json.dumps({**event, "data": None}) + "\n"),
            "event with a negative debit": (self.journal, journal + json.dumps({
                **event, "kind": "model.accounting", "data": {"budget_usd": -1}}) + "\n"),
        }
        for label, (path, text) in damaged.items():
            with self.subTest(label):
                self.summary.write_text(summary)
                self.journal.write_text(journal)
                path.write_text(text)
                saved = self.summary.read_text(), self.journal.read_text()
                with self.assertRaises(ValueError):
                    self.ledger()
                self.assertEqual((self.summary.read_text(), self.journal.read_text()), saved)

    def test_pending_summary_without_saved_reservations_blocks_admission(self):
        ledger = self.ledger()
        ledger.admit_model("active")
        document = json.loads(self.summary.read_text())
        del document["reservations"]
        self.summary.write_text(json.dumps(document))

        replaced = self.ledger()

        self.assertTrue(replaced.model_accounting_incomplete)
        self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_sequence_event_ids_and_evaluation_continue_after_restart(self):
        completed = {"source": "evaluator", "kind": "evaluation.completed", "event_id": "score-1",
                     "data": {"submissions_used": 1, "submissions_limit": 5, "best_score": 0.5}}
        ledger = self.ledger()
        ledger.emit(source="gateway", kind="gateway.test")
        self.assertTrue(ledger.ingest(completed)["accepted"])
        # A sidecar appends this shape itself when the collector is unavailable.
        fallback = {**self.events()[-1], "sequence": None, "event_id": "score-2",
                    "data": {"submissions_used": 2, "submissions_limit": 5, "best_score": 0.75}}
        with self.journal.open("a") as output:
            output.write(json.dumps(fallback) + "\n")

        for path in (None, self.summary):
            with self.subTest(summary="kept" if path is None else "missing"):
                if path:
                    path.unlink()
                replaced = self.ledger()
                sequence = replaced.event_sequence
                self.assertEqual(sequence, max(event["sequence"] or 0 for event in self.events()))
                self.assertEqual(replaced.evaluation,
                                 {"submissions_used": 2, "submissions_limit": 5, "best_score": 0.75})
                for event_id in ("score-1", "score-2"):
                    self.assertEqual(replaced.ingest({**completed, "event_id": event_id}),
                                     {"accepted": False, "duplicate": True, "event_id": event_id})
                self.assertEqual(replaced.emit(source="gateway", kind="gateway.test")["sequence"], sequence + 1)
                sequences = [event["sequence"] for event in self.events() if event["sequence"] is not None]
                self.assertEqual(sequences, list(range(1, sequence + 2)))


if __name__ == "__main__":
    unittest.main()
