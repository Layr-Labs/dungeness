"""A replacement gateway on the same usage directory keeps the run's spend ledger."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gateway_usage import MAX_SAVED_RESERVATIONS, MAX_SUMMARY_BYTES, BudgetExceeded, UsageLedger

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
        self.fresh_directory()

    def fresh_directory(self):
        """Start from an empty usage directory. Each subTest that saves records takes its own."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.outside = Path(directory.name)
        self.root = self.outside / "usage"
        self.summary = self.root / "summary.json"
        self.journal = self.root / "events.jsonl"

    def ledger(self):
        return UsageLedger(RUN, self.root)

    def saved(self):
        return json.loads(self.summary.read_text())

    def usage(self):
        return self.saved()["usage"]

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
        self.assertEqual(set(self.saved()), {"run_id", "usage", "evaluation", "exact_usd", "reservations"})
        self.assertEqual(
            (usage["budget_usd"], usage["normalized_usd"], usage["billed_usd"], usage["model_requests"],
             usage["model_tokens"], usage["model_accounting_state"]),
            (2, 2, 2, 2, 20, "settled"))
        self.assert_rejects(replaced, "model_budget_exhausted")
        with self.assertRaises(BudgetExceeded):
            replaced.reserve("model_requests")
        self.assertEqual(self.journaled_debits(), 2)

    def test_request_search_and_fetch_limits_survive_restart(self):
        limits = ("searches", "fetches", "model_requests")
        with patch.dict(os.environ, {"MAX_MODEL_REQUESTS": "1"}):
            ledger = self.ledger()
            for name in limits:
                ledger.reserve(name)

            replaced = self.ledger()

            self.assertFalse(replaced.model_accounting_incomplete)
            for name in limits:
                with self.subTest(name):
                    with self.assertRaises(BudgetExceeded) as caught:
                        replaced.reserve(name)
                    self.assertEqual(caught.exception.code, "request_budget_exhausted")
            self.assert_rejects(replaced, "request_budget_exhausted")
            self.assertEqual([self.usage()[name] for name in limits], [1, 1, 1])

    def test_exact_spend_survives_restart(self):
        spent = 0.9999999996  # The published fields round this up to the whole $1 limit.
        with patch.dict(os.environ, {"MAX_MODEL_USD": "1"}):
            ledger = self.ledger()
            ledger.admit_model("first", usd=0.5)
            self.settle(ledger, "first", spent, journal=False)
            left = ledger.available_model_usd()
            self.assertEqual((self.usage()["normalized_usd"], self.usage()["budget_usd"]), (1.0, 1.0))

            replaced = self.ledger()

            self.assertEqual(
                (replaced.usd_spent, replaced.budget_usd_spent, replaced.billed_usd_spent), (spent, spent, spent))
            self.assertEqual(replaced.available_model_usd(), left)
            self.assertGreater(left, 0)
            replaced.admit_model("second", usd=left)
            self.assertEqual((self.usage()["normalized_usd"], self.usage()["budget_usd"]), (1.0, 1.0))

    def test_summary_from_before_exact_spend_reloads_without_blocking(self):
        ledger = self.ledger()
        ledger.admit_model("first")
        self.settle(ledger, "first", 0.1234564)  # Published as 0.123456, below the journaled debit.
        document = self.saved()
        del document["exact_usd"], document["reservations"]
        self.summary.write_text(json.dumps(document))

        replaced = self.ledger()

        self.assertFalse(replaced.model_accounting_incomplete)
        self.assertEqual((replaced.usd_spent, replaced.budget_usd_spent), (0.1234564, 0.1234564))

    def test_summary_with_a_non_finite_best_score_keeps_its_spend_and_reloads_without_a_score(self):
        ledger = self.ledger()
        ledger.admit_model("first")
        self.settle(ledger, "first")
        legacy = self.saved()  # An earlier gateway saved neither exact spend nor reservations.
        del legacy["exact_usd"], legacy["reservations"]
        usage, evaluation = legacy["usage"], legacy["evaluation"]
        nan, infinity = float("nan"), float("inf")

        for score in (infinity, -infinity, nan, 10**400):
            with self.subTest(score=score):
                self.summary.write_text(json.dumps({**legacy, "evaluation": {**evaluation, "best_score": score}}))

                replaced = self.ledger()

                self.assertEqual((replaced.usd_spent, replaced.budget_usd_spent, replaced.counts["model_requests"]),
                                 (1.0, 1.0, 1))
                self.assertFalse(replaced.model_accounting_incomplete)
                self.assertIsNone(replaced.evaluation["best_score"])
                saved = json.loads(self.summary.read_text(), parse_constant=self.fail)
                self.assertEqual((saved["usage"]["budget_usd"], saved["evaluation"]["best_score"]), (1.0, None))

        # The same values anywhere else still stop the gateway, with or without that score.
        stray = {
            "spend": {"usage": {**usage, "normalized_usd": infinity}},
            "a count": {"usage": {**usage, "model_requests": nan}},
            "exact spend": {"exact_usd": {"budget_usd": infinity}},
            "a reservation": {"reservations": {"active": {"usd": nan, "tokens": 0}}},
            "a submission count": {"evaluation": {**evaluation, "submissions_used": infinity}},
            "a submission limit": {"evaluation": {**evaluation, "submissions_limit": -infinity}},
            "an unused evaluation field": {"evaluation": {**evaluation, "note": nan}},
            "an unused usage field": {"usage": {**usage, "note": {"nested": [-infinity]}}},
            "a best_score outside evaluation": {"usage": {**usage, "best_score": infinity}},
            "an unused top-level field": {"note": 1e999},
        }
        for label, parts in stray.items():
            for score in (None, infinity):
                with self.subTest(label, score=score):
                    document = {**legacy, **parts}
                    document["evaluation"] = {**document["evaluation"], "best_score": score}
                    self.summary.write_text(json.dumps(document))
                    before = self.summary.read_text()
                    with self.assertRaises(ValueError):
                        self.ledger()
                    self.assertEqual(self.summary.read_text(), before)

    def test_summary_with_a_negative_submissions_limit_keeps_its_spend_and_reloads_without_a_limit(self):
        ledger = self.ledger()
        ledger.admit_model("first")
        self.settle(ledger, "first")
        # An earlier gateway saved the evaluator's limit as it came, even a negative one.
        ledger.ingest({"source": "evaluator", "kind": "evaluation.completed",
                       "data": {"submissions_used": 1, "submissions_limit": -1, "best_score": 0.5}})
        legacy = self.saved()
        del legacy["exact_usd"], legacy["reservations"]
        evaluation = legacy["evaluation"]
        self.summary.write_text(json.dumps(
            {**legacy, "evaluation": {**evaluation, "submissions_limit": -1, "best_score": float("nan")}}))

        replaced = self.ledger()

        self.assertEqual((replaced.usd_spent, replaced.budget_usd_spent, replaced.counts["model_requests"]),
                         (1.0, 1.0, 1))
        self.assertFalse(replaced.model_accounting_incomplete)
        # The event log puts back the finite score that the summary lost, and no limit.
        restored = {"submissions_used": 1, "submissions_limit": None, "best_score": 0.5}
        self.assertEqual((replaced.evaluation, self.saved()["evaluation"]), (restored, restored))

        for limit in (True, "1", 1.5):
            with self.subTest(limit=limit):
                self.summary.write_text(json.dumps({**legacy, "evaluation": {**evaluation, "submissions_limit": limit}}))
                before = self.summary.read_text()
                with self.assertRaises(ValueError):
                    self.ledger()
                self.assertEqual(self.summary.read_text(), before)

    def test_admission_saves_the_request_and_its_hold_in_one_write(self):
        ledger = self.ledger()
        with patch.object(ledger, "_write_summary_locked", wraps=ledger._write_summary_locked) as write:
            ledger.admit_model("active", tokens=40)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(
            (self.usage()["model_requests"], self.saved()["reservations"]),
            (1, {"active": {"usd": 1.0, "tokens": 40}}))
        for request_id in ("", "not one word", "x" * 129):
            with self.subTest(request_id=request_id), self.assertRaises(ValueError):
                ledger.admit_model(request_id)
        self.assertEqual(self.usage()["model_requests"], 1)

    def test_failed_summary_write_counts_and_holds_nothing_so_a_retry_is_admitted(self):
        with patch.dict(os.environ, {"DUNGENESS_MAX_PARALLEL_REQUESTS": "1"}):
            ledger = self.ledger()
            before = self.saved()
            with patch.object(ledger, "_write_summary_locked", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    ledger.admit_model("first", tokens=40)
                with self.assertRaises(OSError):
                    ledger.reserve("searches")
            self.assertEqual((ledger.model_inflight, ledger.model_token_inflight), ({}, {}))
            self.assertEqual((ledger.counts["model_requests"], ledger.counts["searches"]), (0, 0))
            self.assertEqual(self.saved(), before)

            ledger.admit_model("first", tokens=40)  # The only slot and the same ID are free again.
            ledger.reserve("searches")  # So is the only search.

            self.assertEqual((self.usage()["model_requests"], self.usage()["searches"]), (1, 1))
            self.assertEqual(self.saved()["reservations"], {"first": {"usd": 1.0, "tokens": 40}})

    def test_no_crash_point_leaves_the_summary_behind_the_journal(self):
        for label, cut in (("admitted", {}), ("debited", {"journal": False, "finish": False}),
                           ("journaled", {"finish": False}), ("released", {})):
            with self.subTest(label):
                self.fresh_directory()
                ledger = self.ledger()
                for request_id, usd in (("first", 0.1), ("second", 0.2)):
                    ledger.admit_model(request_id)
                    self.settle(ledger, request_id, usd)
                ledger.admit_model("cut")
                if label != "admitted":
                    self.settle(ledger, "cut", 0.3, **cut)
                before = self.saved()

                replaced = self.ledger()

                # Only the hold of the cut request latches. The totals are never behind.
                held = label != "released"
                self.assertEqual(replaced.model_accounting_incomplete, held)
                before["usage"]["model_accounting_state"] = "incomplete" if held else "settled"
                self.assertEqual(self.saved(), before)

    def test_debit_written_before_its_event_survives_restart(self):
        ledger = self.ledger()
        ledger.admit_model("journaled")
        self.settle(ledger, "journaled")
        ledger.admit_model("unjournaled")
        self.settle(ledger, "unjournaled", journal=False, finish=False)
        self.assertEqual(self.journaled_debits(), 1)

        replaced = self.ledger()

        self.assertEqual(self.usage()["budget_usd"], 2)
        self.assertEqual(replaced.available_model_usd(), -1)  # The $2 debit and the $1 hold it never released.
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_missing_or_stale_summary_keeps_journaled_spend_and_blocks_admission(self):
        def lose(_fresh, _held):
            self.summary.unlink()

        cases = {
            "missing": lose,
            "rolled back to the first summary": lambda fresh, _held: self.summary.write_bytes(fresh),
            "rolled back to before its debit": lambda _fresh, held: self.summary.write_bytes(held),
        }
        for label, damage in cases.items():
            with self.subTest(label):
                self.fresh_directory()
                ledger = self.ledger()
                fresh = self.summary.read_bytes()
                ledger.admit_model("first")
                held = self.summary.read_bytes()
                self.settle(ledger, "first", 0.5)
                damage(fresh, held)

                replaced = self.ledger()

                usage = self.usage()
                self.assertEqual(
                    (usage["budget_usd"], usage["normalized_usd"], usage["billed_usd"], usage["model_requests"],
                     usage["model_tokens"], usage["model_accounting_state"]),
                    (0.5, 0.5, 0.5, 1, 10, "incomplete"))
                self.assert_rejects(replaced, "model_accounting_incomplete")
                self.assertTrue(self.ledger().model_accounting_incomplete)

    def test_missing_summary_blocks_admission_only_after_a_ledger_wrote_events(self):
        self.root.mkdir()
        fallback = {"run_id": RUN, "sequence": None, "source": "gateway", "kind": "gateway.started", "data": {}}
        self.journal.write_text(json.dumps(fallback) + "\n")
        ledger = self.ledger()
        self.assertFalse(ledger.model_accounting_incomplete)
        ledger.admit_model("active")
        ledger.emit(source="gateway", kind="gateway.model_request_admitted")
        self.summary.unlink()

        replaced = self.ledger()

        self.assertEqual(replaced.model_inflight, {})
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_events_latch_incomplete_accounting_without_a_summary(self):
        for label, receipt in (("null budget_usd", {"usd": None}), ("missing receipt", {"usd": 0.0, "receipt": False})):
            with self.subTest(label):
                self.fresh_directory()
                ledger = self.ledger()
                ledger.admit_model("lost")
                self.settle(ledger, "lost", finish=False, **receipt)
                self.summary.unlink()

                replaced = self.ledger()

                self.assertTrue(replaced.model_accounting_incomplete)
                self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
                self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_missing_receipt_journaled_before_finish_model_latches_on_restart(self):
        ledger = self.ledger()
        ledger.admit_model("lost")
        self.settle(ledger, "lost", 0.0, finish=False, receipt=False)
        self.assertFalse(ledger.model_accounting_incomplete)
        self.assertEqual(self.usage()["model_accounting_state"], "pending")

        replaced = self.ledger()

        self.assertEqual(replaced.model_inflight, ledger.model_inflight)
        self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_journaled_missing_receipt_alone_blocks_admission_after_restart(self):
        ledger = self.ledger()
        ledger.admit_model("lost")
        self.settle(ledger, "lost", 0.0, finish=False, receipt=False)
        ledger.finish_model("lost", accounted=True)  # A release that did not latch the missing receipt.
        # The summary is intact, settled and not behind the journal, so only the event can block.
        self.assertEqual((self.usage()["model_accounting_state"], self.saved()["reservations"]), ("settled", {}))
        self.assertEqual(self.events()[-1]["data"]["accounting_method"], "unavailable")

        replaced = self.ledger()

        self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_both_incomplete_latches_survive_restart(self):
        def missing_budget(ledger):
            ledger.add_model_usage(billed_tokens=10, normalized_usd=0.5, billed_usd=None, budget_usd=None)

        def missing_receipt(ledger):
            ledger.finish_model("lost", accounted=False)

        for latch in (missing_budget, missing_receipt):
            with self.subTest(latch.__name__):
                self.fresh_directory()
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

    def test_active_reservations_survive_restart(self):
        for holds in (1, 2):
            with self.subTest(holds=holds):
                self.fresh_directory()
                ledger = self.ledger()
                for index in range(holds):
                    ledger.admit_model(f"active-{index}", tokens=40)
                usd, tokens = dict(ledger.model_inflight), dict(ledger.model_token_inflight)

                self.ledger()
                replaced = self.ledger()

                self.assertEqual((replaced.model_inflight, replaced.model_token_inflight), (usd, tokens))
                self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
                self.assertEqual(replaced.available_model_usd(), 2 - holds)
                self.assert_rejects(replaced, "model_accounting_incomplete", usd=0.5)

    def test_call_cut_before_its_receipt_blocks_admission_after_restart(self):
        ledger = self.ledger()
        ledger.admit_model("cut")  # Holds $1 of the $2 limit.
        charge = 2.0  # What the provider bills for it. The gateway stops before that receipt arrives.

        replaced = self.ledger()

        self.assertEqual(replaced.model_inflight, {"cut": 1.0})
        # The hold alone would admit a second $1 call, for $3 against the $2 limit.
        self.assertGreater(charge + replaced.available_model_usd(), replaced.usd_limit)
        self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
        self.assert_rejects(replaced, "model_accounting_incomplete")
        with self.assertRaises(BudgetExceeded) as caught:
            replaced.reserve("model_requests")
        self.assertEqual(caught.exception.code, "model_accounting_incomplete")
        self.assert_rejects(self.ledger(), "model_accounting_incomplete")

    def test_journal_without_a_final_newline_is_repaired_before_the_next_append(self):
        self.ledger().emit(source="gateway", kind="gateway.first")
        cut = self.journal.read_bytes().removesuffix(b"\n")
        self.journal.write_bytes(cut)

        # The line limit counts the record without its newline, so a record of exactly
        # that size still loads once it is repaired.
        with patch("gateway_usage.MAX_EVENT_LINE_BYTES", len(cut)):
            self.ledger()
            self.assertEqual(self.journal.read_bytes(), cut + b"\n")
            self.ledger()
        self.ledger().emit(source="gateway", kind="gateway.second")
        replaced = self.ledger()

        self.assertEqual([event["kind"] for event in self.events()], ["gateway.first", "gateway.second"])
        self.assertEqual(replaced.event_sequence, 2)

    def test_journal_removed_or_swapped_during_the_reload_is_refused_and_left_alone(self):
        def remove(_cut):
            self.journal.unlink()

        def swap(cut):
            self.journal.rename(self.outside / "read")
            self.journal.write_bytes(cut)
            self.journal.chmod(0o640)

        real_open = os.open
        for tamper in (remove, swap):
            with self.subTest(tamper.__name__):
                self.fresh_directory()
                self.ledger().emit(source="gateway", kind="gateway.first")
                cut = self.journal.read_bytes().removesuffix(b"\n")
                self.journal.write_bytes(cut)

                def open_after_tamper(path, flags, *args, **kwargs):
                    if flags & os.O_APPEND:  # The repair is the reload's only append.
                        tamper(cut)
                    return real_open(path, flags, *args, **kwargs)

                with patch("gateway_usage.os.open", open_after_tamper), self.assertRaises(ValueError):
                    self.ledger()

                if tamper is remove:
                    self.assertFalse(self.journal.exists())  # The repair did not create it again.
                else:
                    self.assertEqual((self.journal.read_bytes(), (self.outside / "read").read_bytes()), (cut, cut))
                    self.assertEqual(self.journal.stat().st_mode & 0o777, 0o640)  # Nor repair the other file's mode.

    def test_damaged_or_foreign_records_stop_the_gateway(self):
        ledger = self.ledger()
        ledger.admit_model("first")
        self.settle(ledger, "first")
        ledger.admit_model("active")
        summary, journal = self.summary.read_text(), self.journal.read_text()
        document = json.loads(summary)
        event = json.loads(journal.splitlines()[0])
        hold = {"usd": 1.0, "tokens": 0}

        def with_usage(**fields):
            return json.dumps({**document, "usage": {**document["usage"], **fields}})

        def with_part(name, **fields):
            return json.dumps({**document, name: {**document[name], **fields}})

        def with_holds(holds):
            return json.dumps({**document, "reservations": holds})

        def with_event(drop=(), **fields):
            data = {key: value for key, value in {**event["data"], **fields}.items() if key not in drop}
            return journal + json.dumps({**event, "data": data}) + "\n"

        overflow = with_event(normalized_usd=1e308) + with_event(normalized_usd=1e308)[len(journal):]
        damaged = {
            "summary is not JSON": (self.summary, summary[:-5]),
            "summary is not an object": (self.summary, "[]"),
            "summary is too large": (self.summary, summary + " " * MAX_SUMMARY_BYTES),
            "summary from another run": (self.summary, json.dumps({**document, "run_id": "other"})),
            "summary without usage": (self.summary, json.dumps({"run_id": RUN})),
            "summary with negative spend": (self.summary, with_usage(budget_usd=-1)),
            "summary with NaN spend": (self.summary, with_usage(normalized_usd=float("nan"))),
            "summary with Infinity spend": (self.summary, with_usage(normalized_usd=float("inf"))),
            "summary with spend past float range": (self.summary, with_usage(budget_usd=10**400)),
            "summary with a fractional count": (self.summary, with_usage(model_requests=1.5)),
            "summary with an unknown state": (self.summary, with_usage(model_accounting_state="fine")),
            "summary settled with a reservation": (self.summary, with_usage(model_accounting_state="settled")),
            "summary with NaN outside the ledger fields": (self.summary, json.dumps({**document, "note": float("nan")})),
            "summary with a list for its best_score": (self.summary, with_part("evaluation", best_score=[float("nan")])),
            "summary with a text best_score": (self.summary, with_part("evaluation", best_score="0.5")),
            "summary with exact spend below its usage": (self.summary, with_part("exact_usd", budget_usd=0)),
            "summary with NaN exact spend": (self.summary, with_part("exact_usd", normalized_usd=float("nan"))),
            "summary with exact spend that is not an object": (self.summary, json.dumps({**document, "exact_usd": 1})),
            "summary with a text reservation": (self.summary, with_holds({"active": {"usd": "1", "tokens": 0}})),
            "summary with a NaN reservation": (self.summary, with_holds({"active": {"usd": float("nan"), "tokens": 0}})),
            "summary with an empty reservation ID": (self.summary, with_holds({"": hold})),
            "summary with a reservation ID that is not one word": (self.summary, with_holds({"not one word": hold})),
            "summary with an oversized reservation ID": (self.summary, with_holds({"x" * 129: hold})),
            "summary with too many reservations": (
                self.summary, with_holds({str(index): hold for index in range(MAX_SAVED_RESERVATIONS + 1)})),
            "summary with reservations that sum past float range": (
                self.summary, with_holds({name: {"usd": 1e308, "tokens": 0} for name in ("first", "second")})),
            "event line is not JSON": (self.journal, journal + '{"run_id": "restart-te'),
            "event line is blank": (self.journal, journal + "\n"),
            "event from another run": (self.journal, journal + json.dumps({**event, "run_id": "other"}) + "\n"),
            "event without data": (self.journal, journal + json.dumps({**event, "data": None}) + "\n"),
            "event with a negative debit": (self.journal, with_event(budget_usd=-1)),
            "event with a NaN debit": (self.journal, with_event(normalized_usd=float("nan"))),
            "event with an Infinity debit": (self.journal, with_event(budget_usd=float("inf"))),
            "event with a debit past float range": (self.journal, with_event(billed_usd=10**400)),
            "events that sum past float range": (self.journal, overflow),
            # Refused before the reload repairs the missing newline, so the file stays as it was.
            "events that sum past float range, the last without its newline": (
                self.journal, overflow.removesuffix("\n")),
            "event with an unknown accounting_method": (self.journal, with_event(accounting_method="invoice")),
            "event with a list accounting_method": (self.journal, with_event(accounting_method=[])),
            "event without accounting_method": (self.journal, with_event(drop=("accounting_method",))),
            "event without billed_tokens": (self.journal, with_event(drop=("billed_tokens",))),
            "event without normalized_usd": (self.journal, with_event(drop=("normalized_usd",))),
        }
        for label, (path, text) in damaged.items():
            with self.subTest(label):
                self.fresh_directory()
                self.root.mkdir()
                self.summary.write_text(summary)
                self.journal.write_text(journal)
                (self.root / path.name).write_text(text)
                saved = self.summary.read_text(), self.journal.read_text()
                with self.assertRaises(ValueError):
                    self.ledger()
                self.assertEqual((self.summary.read_text(), self.journal.read_text()), saved)

    def test_overlong_event_line_stops_the_gateway(self):
        self.ledger().emit(source="gateway", kind="gateway.test", data={"text": "x" * 4096})
        with patch("gateway_usage.MAX_EVENT_LINE_BYTES", 4096), self.assertRaises(ValueError):
            self.ledger()

    def test_links_and_pipes_are_refused_instead_of_read_or_treated_as_missing(self):
        def live_symlink(path):
            path.rename(self.outside / "target")
            path.symlink_to(self.outside / "target")

        def broken_symlink(path):
            path.unlink()
            path.symlink_to(self.outside / "absent")

        def hard_link(path):
            os.link(path, self.outside / "second-name")

        def pipe(path):
            path.unlink()
            os.mkfifo(path)

        refusals = ((live_symlink, OSError), (broken_symlink, OSError), (hard_link, ValueError), (pipe, ValueError))
        for name in ("summary.json", "events.jsonl"):
            for plant, refusal in refusals:
                with self.subTest(name, plant=plant.__name__):
                    self.fresh_directory()
                    ledger = self.ledger()
                    ledger.admit_model("first")
                    self.settle(ledger, "first")
                    saved = (self.root / name).read_bytes()
                    plant(self.root / name)

                    with self.assertRaises(refusal):
                        self.ledger()

                    self.assertFalse((self.outside / "absent").exists())
                    for kept in ("target", "second-name"):
                        if (self.outside / kept).exists():
                            self.assertEqual((self.outside / kept).read_bytes(), saved)

    def test_non_finite_event_content_loads_but_never_reaches_the_ledger(self):
        completed = {"source": "evaluator", "kind": "evaluation.completed", "data": {
            "submissions_used": 1, "submissions_limit": -1, "operation": "score", "status": "ok"}}
        ledger = self.ledger()
        ledger.timeline({"kind": "model.request", "request": {"temperature": float("nan")}})
        for scores in ({"best_score": float("inf"), "score": float("nan")}, {"best_score": 10**400}):
            ledger.ingest({**completed, "data": {**completed["data"], **scores}})
        self.assertIn("NaN", self.journal.read_text())

        replaced = self.ledger()

        for evaluation in (ledger.evaluation, replaced.evaluation,
                           json.loads(self.summary.read_text(), parse_constant=self.fail)["evaluation"]):
            self.assertEqual(evaluation, {"submissions_used": 1, "submissions_limit": None, "best_score": None})

    def test_pending_summary_without_saved_reservations_blocks_admission(self):
        ledger = self.ledger()
        ledger.admit_model("active")
        document = self.saved()
        del document["reservations"]
        self.summary.write_text(json.dumps(document))

        replaced = self.ledger()

        self.assertTrue(replaced.model_accounting_incomplete)
        self.assertEqual(self.usage()["model_accounting_state"], "incomplete")
        self.assert_rejects(replaced, "model_accounting_incomplete")

    def test_sequence_event_ids_and_evaluation_continue_after_restart(self):
        completed = {"source": "evaluator", "kind": "evaluation.completed", "event_id": "score-1",
                     "data": {"submissions_used": 1, "submissions_limit": 5, "best_score": 0.5}}
        for summary in ("kept", "missing"):
            with self.subTest(summary=summary):
                self.fresh_directory()
                ledger = self.ledger()
                ledger.emit(source="gateway", kind="gateway.test")
                self.assertTrue(ledger.ingest(completed)["accepted"])
                # A sidecar appends this shape itself when the collector is unavailable.
                fallback = {**self.events()[-1], "sequence": None, "event_id": "score-2",
                            "data": {"submissions_used": 2, "submissions_limit": 5, "best_score": 0.75}}
                with self.journal.open("a") as output:
                    output.write(json.dumps(fallback) + "\n")
                if summary == "missing":
                    self.summary.unlink()

                replaced = self.ledger()

                sequence = replaced.event_sequence
                self.assertEqual(sequence, max(event["sequence"] or 0 for event in self.events()))
                self.assertEqual(replaced.evaluation,
                                 {"submissions_used": 2, "submissions_limit": 5, "best_score": 0.75})
                self.assertEqual(replaced.model_accounting_incomplete, summary == "missing")
                for event_id in ("score-1", "score-2"):
                    self.assertEqual(replaced.ingest({**completed, "event_id": event_id}),
                                     {"accepted": False, "duplicate": True, "event_id": event_id})
                self.assertEqual(replaced.emit(source="gateway", kind="gateway.test")["sequence"], sequence + 1)
                sequences = [event["sequence"] for event in self.events() if event["sequence"] is not None]
                self.assertEqual(sequences, list(range(1, sequence + 2)))

    def test_duplicate_score_event_does_not_roll_back_the_best_score(self):
        ledger = self.ledger()
        for used in (1, 2):
            ledger.ingest({"source": "evaluator", "kind": "evaluation.completed", "event_id": f"score-{used}",
                           "data": {"submissions_used": used, "best_score": used}})
        # A sidecar appends its event itself when the collector does not answer, even one that was saved.
        with self.journal.open("a") as output:
            output.write(json.dumps({**self.events()[0], "sequence": None}) + "\n")

        replaced = self.ledger()

        self.assertEqual((replaced.evaluation["best_score"], self.saved()["evaluation"]["best_score"]), (2, 2))
        self.assertEqual(replaced.event_sequence, 2)
        self.assertEqual(replaced.emit(source="gateway", kind="gateway.test")["sequence"], 3)


if __name__ == "__main__":
    unittest.main()
