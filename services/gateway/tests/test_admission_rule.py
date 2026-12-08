"""Run the gateway admission rule against synthetic usage and provider responses."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

import gateway_usage as usage
from gateway_request_policy import validate_model_request
from gateway_runtime import Gateway
from test_request_policy import harness, request_body, route


def journal_events(directory):
    journal = directory / "events.jsonl"
    return [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []


class AdmissionRuleTests(unittest.IsolatedAsyncioTestCase):
    def test_restart_keeps_a_provider_bill_from_an_older_ledger(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"MAX_MODEL_USD": "1"}):
            path = Path(directory)
            ledger = usage.UsageLedger("legacy-budget", path)
            ledger.admit_model("first")
            ledger.add_model_usage(billed_tokens=3, normalized_usd=.001, billed_usd=1.01, budget_usd=1.01)
            ledger.emit(source="gateway", kind="model.accounting", data={
                "billed_tokens": 3, "normalized_usd": .001, "billed_usd": 1.01,
                "budget_usd": 1.01, "accounting_method": "gateway",
            })
            ledger.finish_model("first", accounted=True)
            replaced = usage.UsageLedger("legacy-budget", path)
            self.assertEqual(replaced.budget_usd_spent, 1.01)
            self.assertAlmostEqual(replaced.available_model_usd(), -.01)
            self.assertEqual(replaced.status()["remaining"]["budget_usd"], 0.0)
            with self.assertRaises(usage.BudgetExceeded) as stop:
                replaced.admit_model("second")
            self.assertEqual(stop.exception.code, "model_budget_exhausted")

    async def test_a_missing_provider_bill_is_recorded_and_the_run_continues(self):
        async with harness(max_usd="1") as (client, runtime, calls):
            url = route("openrouter", "responses")
            body = request_body("openrouter", "responses")
            with patch("gateway_runtime.openrouter_charge", return_value=("gen-fixture", None, "unavailable")):
                first = await client.post(url, json=body)
                self.assertEqual(first.status_code, 200, first.text)
                second = await client.post(url, json=body)
                self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(len(calls), 2)
            self.assertFalse(runtime.ledger.model_accounting_incomplete)
            self.assertIsNone(runtime.ledger.status()["usage"]["billed_usd"])
            self.assertGreater(runtime.ledger.usd_spent, 0)
            self.assertEqual(runtime.ledger.budget_usd_spent, runtime.ledger.usd_spent)
            entries = [event["data"] for event in journal_events(runtime.ledger.directory)
                       if event["kind"] == "model.accounting"]
            self.assertEqual([(entry["billed_usd"], entry["billing_source"], entry["upstream_request_id"])
                              for entry in entries], [(None, "unavailable", "gen-fixture")] * 2)
            self.assertTrue(all(entry["budget_usd"] == entry["normalized_usd"] > 0 for entry in entries))
            replaced = usage.UsageLedger(runtime.run_id, runtime.ledger.directory)
            self.assertEqual(replaced.status()["usage"], runtime.ledger.status()["usage"])
            replaced.admit_model("after-restart")
            replaced.finish_model("after-restart", accounted=True)

    def test_invalid_model_allowlist_is_refused_before_writing_usage(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": directory,
            "DUNGENESS_ALLOWED_MODELS": "{}",
        }):
            with self.assertRaisesRegex(ValueError, "Invalid model allowlist"):
                Gateway()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_incomplete_accounting_takes_precedence_over_other_limits(self):
        for limit, max_usd, max_tokens in (
            ("model_tokens", "1", "2"),
            ("model_requests", "", ""),
        ):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"MAX_MODEL_USD": max_usd, "MAX_MODEL_TOKENS": max_tokens, "MAX_MODEL_REQUESTS": "1"},
            ):
                ledger = usage.UsageLedger("incomplete-accounting", Path(directory))
                ledger.reserve("model_requests")
                ledger.add_model_usage(billed_tokens=2, normalized_usd=0, budget_usd=None)
                self.assertEqual(ledger.counts[limit], ledger.limits[limit])
                with self.assertRaises(usage.BudgetExceeded) as stop:
                    ledger.reserve("model_requests")
                self.assertEqual(stop.exception.code, "model_accounting_incomplete")

    def test_negative_normalized_cost_counts_as_zero_cost(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"MAX_MODEL_USD": "1"}):
            ledger = usage.UsageLedger("negative-cost", Path(directory))
            ledger.add_model_usage(billed_tokens=1, normalized_usd=-0.01)
            self.assertEqual(ledger.usd_spent, 0)
            self.assertEqual(ledger.zero_cost_model_requests, 1)

    def test_invalid_dollar_caps_are_refused_before_writing_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            for amount in ("nan", "inf", "-inf", "-1"):
                with self.subTest(amount=amount), patch.dict(os.environ, {"MAX_MODEL_USD": amount}):
                    with self.assertRaisesRegex(ValueError, "MAX_MODEL_USD must be finite and nonnegative"):
                        usage.UsageLedger("invalid-cap", Path(directory))
                    self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_zero_cost_calls_stop_a_funded_run_and_the_stop_survives_restart(self):
        with patch.object(usage, "ZERO_COST_MODEL_CALLS", 2):
            async with harness(max_usd="1") as (client, runtime, _):
                calls = []

                def reject_upstream(request):
                    calls.append(request)
                    return httpx.Response(400, json={"error": {"type": "invalid_request_error"}})

                await runtime.client.aclose()
                runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(reject_upstream))
                url = route("openai", "responses")
                body = request_body("openai", "responses")
                for _ in range(2):
                    response = await client.post(url, json=body)
                    self.assertEqual(response.status_code, 400, response.text)
                stopped = await client.post(url, json=body)
                self.assertEqual(stopped.status_code, 429, stopped.text)
                self.assertEqual(stopped.json()["code"], "request_budget_exhausted")
                self.assertEqual(stopped.json()["run_action"], "stop")
                self.assertEqual(stopped.json()["action"], "stop_and_report")
                self.assertEqual(len(calls), 2)
                self.assertFalse(runtime.ledger.model_accounting_incomplete)

                directory = runtime.ledger.directory
                events = journal_events(directory)
                self.assertEqual([event["data"]["normalized_usd"] for event in events
                                  if event["kind"] == "model.accounting"], [0, 0])
                replaced = usage.UsageLedger(runtime.run_id, directory)
                self.assertEqual(replaced.zero_cost_model_requests, 2)
                for check in (replaced.check_model_budget, lambda: replaced.reserve("model_requests")):
                    with self.assertRaises(usage.BudgetExceeded) as stop:
                        check()
                    self.assertEqual(stop.exception.code, "request_budget_exhausted")
                    self.assertEqual(stop.exception.details["run_action"], "stop")

    def test_paid_calls_can_exceed_both_request_counts(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(usage, "ZERO_COST_MODEL_CALLS", 2), patch.dict(
            os.environ, {"MAX_MODEL_USD": "1", "MAX_MODEL_REQUESTS": "1", "MAX_MODEL_TOKENS": ""},
        ):
            ledger = usage.UsageLedger("paid-calls", Path(directory))
            for i in range(4):
                request_id = f"paid-{i}"
                ledger.admit_model(request_id)
                ledger.add_model_usage(billed_tokens=3, normalized_usd=.001)
                ledger.finish_model(request_id, accounted=True)
            self.assertEqual(ledger.counts["model_requests"], 4)
            self.assertEqual(ledger.zero_cost_model_requests, 0)

    def test_a_request_count_does_not_stop_a_run_that_has_a_dollar_budget(self):
        for funded, request_cap in ((True, None), (True, ""), (True, "1"), (False, "1")):
            with self.subTest(funded=funded, request_cap=request_cap), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"MAX_MODEL_USD": "1" if funded else "", "MAX_MODEL_TOKENS": ""}
            ):
                if request_cap is None:
                    os.environ.pop("MAX_MODEL_REQUESTS", None)
                else:
                    os.environ["MAX_MODEL_REQUESTS"] = request_cap
                ledger = usage.UsageLedger("request-count", Path(directory))
                ledger.admit_model("first")
                ledger.add_model_usage(billed_tokens=10, normalized_usd=.001)
                ledger.finish_model("first", accounted=True)
                if funded:
                    ledger.admit_model("second")
                    self.assertIsNone(ledger.status()["limits"]["model_requests"])
                    self.assertIsNone(ledger.status()["remaining"]["model_requests"])
                else:
                    with self.assertRaises(usage.BudgetExceeded) as stop:
                        ledger.admit_model("second")
                    self.assertEqual(stop.exception.code, "request_budget_exhausted")

    async def test_more_than_one_completion_per_call_is_refused_on_every_run(self):
        for bounded in ("0", "1"):
            with patch.dict(os.environ, {"DUNGENESS_BOUNDED_REQUESTS": bounded}):
                for token_cap in (None, 1_000_000):
                    async with harness(token_cap=token_cap) as (client, _, calls):
                        for key, operation, body in (
                            ("n", "chat/completions", request_body("openrouter", "chat/completions")),
                            ("best_of", "completions", {"model": "openai/gpt-5.6-sol", "prompt": "solve locally"}),
                        ):
                            url = route("openrouter", operation)
                            for fields in ({}, {key: None}, {key: 1}):
                                with self.subTest(token_cap=token_cap, key=key, fields=fields):
                                    before = len(calls)
                                    reply = await client.post(url, json={**body, **fields})
                                    self.assertEqual(reply.status_code, 200, reply.text)
                                    self.assertEqual(len(calls), before + 1)
                            for value in (2, 0, 1.0, True, "1"):
                                with self.subTest(token_cap=token_cap, key=key, value=value):
                                    before = len(calls)
                                    reply = await client.post(url, json={**body, key: value})
                                    self.assertEqual(reply.status_code, 400, reply.text)
                                    self.assertEqual(reply.json()["diagnostic"]["code"], "request_policy_rejected")
                                    with self.assertRaisesRegex(ValueError, "one generated completion"):
                                        validate_model_request("openrouter", operation, {**body, key: value})
                                    self.assertEqual(len(calls), before)
