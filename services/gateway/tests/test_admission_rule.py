"""Run the gateway admission rule against synthetic usage and provider responses."""

from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

import gateway_pricing as pricing
import gateway_runtime
import gateway_usage as usage
from gateway_request_policy import validate_model_request
from gateway_runtime import Gateway
from test_request_policy import harness, request_body, route
from test_usage_ledger_restart import USAGE_KEYS

RULE = "actual-spend-admission-v2"


def journal_events(directory):
    journal = directory / "events.jsonl"
    return [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []


class AdmissionPricingTests(unittest.TestCase):
    def test_headroom_is_four_times_the_dearest_call_at_list_prices(self):
        amounts = {
            ("*", "openai/gpt-6-astra"): ("34.60", "138.40"),
            ("amazon-bedrock-claude", "anthropic/claude-fable-5"): ("26.40", "105.60"),
            ("amazon-bedrock-claude", "anthropic/claude-fable-5.1"): ("26.40", "105.60"),
            ("amazon-bedrock-claude", "anthropic/claude-fable-5.2"): ("21.12", "84.48"),
            ("openrouter", "anthropic/claude-fable-5.1"): ("16.40", "65.60"),
            ("*", "anthropic/claude-opus-5.5"): ("10.56", "42.24"),
            ("*", "anthropic/claude-opus-5"): ("8.20", "32.80"),
            ("amazon-bedrock-claude", "anthropic/claude-sonnet-5.5"): ("5.28", "21.12"),
            ("amazon-bedrock-claude", "anthropic/claude-haiku-5.5"): ("1.32", "5.28"),
        }
        for (provider, model), (call, headroom) in amounts.items():
            with self.subTest(provider=provider, model=model):
                entries = [entry for entry in pricing.MODEL_PRICING if entry["upstream_id"] == model
                           and provider in ("*", entry["provider"])]
                self.assertTrue(entries)
                for entry in entries:
                    price, allowance = pricing.admission_headroom_usd(None, 4, [entry])
                    self.assertEqual(Decimal(str(price)), Decimal(call))
                    self.assertEqual(Decimal(str(allowance)), Decimal(headroom))

    def test_headroom_rounds_up_after_multiplying_the_exact_price(self):
        entry = {"input_per_mtok": .0000004, "cache_write_per_mtok": None, "output_per_mtok": 0}
        self.assertEqual(pricing.admission_headroom_usd(None, 4, [entry]), (.000001, .000002))

    def test_no_call_within_the_sizing_costs_more_than_the_dearest_call(self):
        self.assertEqual(pricing.LARGEST_CALL_INPUT_TOKENS, 1_000_000)
        self.assertEqual(pricing.LARGEST_CALL_OUTPUT_TOKENS, 128_000)
        for entry in pricing.MODEL_PRICING:
            sizes = [pricing.LARGEST_CALL_INPUT_TOKENS]
            if tier := entry.get("long_context"):
                threshold = tier["threshold_input_tokens"]
                sizes.extend(size for size in (threshold, threshold + 1)
                             if size <= pricing.LARGEST_CALL_INPUT_TOKENS)
            cap, _ = pricing.admission_headroom_usd(None, 4, [entry])
            for size in sizes:
                tokens = {"input_tokens": size, "output_tokens": pricing.LARGEST_CALL_OUTPUT_TOKENS}
                rates, tier_name = pricing.request_pricing_rates(tokens, entry)
                buckets = [{}, {"cached_input_tokens": size},
                           {"cache_write_input_tokens": size, "cache_write_1h_input_tokens": 0}]
                if "cache_write_1h_per_mtok" in rates:
                    buckets.append({"cache_write_input_tokens": size, "cache_write_1h_input_tokens": size})
                for bucket in buckets:
                    with self.subTest(provider=entry["provider"], model=entry["upstream_id"],
                                      input_tokens=size, tier=tier_name, bucket=bucket):
                        self.assertLessEqual(round(pricing.request_usd({**tokens, **bucket}, entry), 6), cap)


class AdmissionRuleTests(unittest.IsolatedAsyncioTestCase):
    async def test_overrun_uses_known_openrouter_bill_when_higher_than_list_price(self):
        for list_price, bill in ((0.90, 1.20), (1.20, 0.001)):
            with self.subTest(list_price=list_price, bill=bill), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {
                    "TESTBED_USAGE_DIR": directory, "MAX_MODEL_USD": "1", "MAX_MODEL_TOKENS": "",
                    "DUNGENESS_ALLOWED_MODELS": '[["openrouter","anthropic/claude-opus-5.5"]]',
                },
            ), patch.object(gateway_runtime, "ACCESS_SELECTION", {}):
                path = Path(directory)
                summary = path / "summary.json"
                runtime = Gateway()
                await runtime.client.aclose()
                runtime.ledger.add_model_usage(
                    billed_tokens=3, normalized_usd=list_price, billed_usd=bill, budget_usd=bill,
                )
                with self.assertRaises(usage.BudgetExceeded) as stop:
                    runtime.ledger.check_model_budget()
                self.assertEqual(stop.exception.code, "model_budget_exhausted")
                self.assertEqual(json.loads(summary.read_text())["admission"]["overrun_usd"], 0.2)

                usage.UsageLedger(runtime.run_id, path)
                self.assertEqual(json.loads(summary.read_text())["admission"]["overrun_usd"], 0.2)
                replacement = Gateway()
                await replacement.client.aclose()
                self.assertEqual(json.loads(summary.read_text())["admission"]["overrun_usd"], 0.2)

    async def test_gateway_writes_one_admission_record_and_an_identical_restart_adds_none(self):
        config = gateway_runtime.DEFAULT_MODEL_ACCESS["openrouter"]
        selection = {"openrouter": {"endpoint": config["upstream_default"],
                                    "authentication": config["authentication_method"]}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": directory, "MAX_MODEL_USD": "20", "MAX_MODEL_TOKENS": "",
            "DUNGENESS_ALLOWED_MODELS": '[["openrouter","anthropic/claude-opus-5.5"]]',
        }), patch.object(gateway_runtime, "ACCESS_SELECTION", selection):
            path = Path(directory)
            runtime = gateway_runtime.Gateway()
            await runtime.client.aclose()
            events = journal_events(path)
            self.assertEqual([(event["sequence"], event["kind"]) for event in events],
                             [(1, "gateway.admission"), (2, "gateway.model.access")])
            data = events[0]["data"]
            self.assertEqual(data, {
                "rule": RULE, "spend_cap_usd": 20., "token_cap": None, "request_cap": None,
                "zero_cost_call_cap": 1000,
                "simultaneous_calls": 4, "waiting_calls": 16,
                "largest_call_tokens": {"input": 1_000_000, "output": 128_000},
                "dearest_call_usd": 10.56, "headroom_usd": 42.24,
            })
            summary = json.loads((path / "summary.json").read_text())
            self.assertEqual(set(summary), {"run_id", "usage", "evaluation", "exact_usd", "reservations", "admission"})
            self.assertEqual(set(summary["usage"]), USAGE_KEYS)
            self.assertEqual(summary["admission"], {**data, "overrun_usd": 0.})
            replacement = gateway_runtime.Gateway()
            await replacement.client.aclose()
            self.assertEqual([event for event in journal_events(path) if event["kind"] == "gateway.admission"],
                             events[:1])
            replacement.ledger.add_model_usd(22.)
            writes = []
            write_summary = usage.UsageLedger._write_summary_locked

            def capture_summary(ledger):
                write_summary(ledger)
                saved = json.loads((path / "summary.json").read_text())["admission"]
                count = sum(event["kind"] == "gateway.admission" for event in journal_events(path))
                writes.append((saved, count))

            with patch.dict(os.environ, {"MAX_MODEL_USD": "21"}), patch.object(
                usage.UsageLedger, "_write_summary_locked", capture_summary,
            ):
                replacement = gateway_runtime.Gateway()
                await replacement.client.aclose()
            expected = {**data, "spend_cap_usd": 21., "overrun_usd": 1.}
            self.assertEqual(json.loads((path / "summary.json").read_text())["admission"], expected)
            records = [event for event in journal_events(path) if event["kind"] == "gateway.admission"]
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0], events[0])
            self.assertEqual(records[1]["data"], {**data, "spend_cap_usd": 21.})
            with patch.dict(os.environ, {"MAX_MODEL_USD": "23"}):
                usage.UsageLedger(replacement.run_id, path)
            self.assertEqual(json.loads((path / "summary.json").read_text())["admission"], expected)
            self.assertEqual(writes, [(expected, 1)])

    async def test_uncapped_run_with_an_unpriced_allowlist_records_null_amounts(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": directory, "MAX_MODEL_USD": "", "MAX_MODEL_REQUESTS": "1", "MAX_MODEL_TOKENS": "",
            "DUNGENESS_ALLOWED_MODELS": '[["openai","unpriced"]]',
        }):
            path = Path(directory)
            runtime = gateway_runtime.Gateway()
            await runtime.client.aclose()
            events = journal_events(path)
            self.assertEqual([event["kind"] for event in events], ["gateway.admission"])
            event = events[0]
            summary = json.loads((path / "summary.json").read_text())["admission"]
            self.assertEqual(summary, {**event["data"], "overrun_usd": None})
            self.assertEqual(event["data"], {
                "rule": RULE, "spend_cap_usd": None, "token_cap": None, "request_cap": 1,
                "zero_cost_call_cap": None, "simultaneous_calls": 4, "waiting_calls": 16,
                "largest_call_tokens": {"input": 1_000_000, "output": 128_000},
                "dearest_call_usd": None, "headroom_usd": None,
            })
            self.assertNotIn("overrun_usd", event["data"])
            self.assertIsNone(summary["overrun_usd"])

    async def test_rejected_startup_writes_no_admission_event(self):
        for selection, proxy, error in (
            ({"anthropic": {}}, "", "matching model allowlist"),
            ({"openai": {"endpoint": "https://invalid.test", "authentication": "bearer"}},
             "", "identify one approved route"),
            ({}, "https://invalid.test", "Invalid trusted model proxy"),
        ):
            with self.subTest(selection=selection, proxy=proxy), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"TESTBED_USAGE_DIR": directory, "DUNGENESS_MODEL_HTTPS_PROXY": proxy,
                             "DUNGENESS_ALLOWED_MODELS": '[["openai","gpt-5.6-sol"]]'},
            ), patch.object(gateway_runtime, "ACCESS_SELECTION", selection):
                with self.assertRaisesRegex(ValueError, error):
                    gateway_runtime.Gateway()
                self.assertEqual(journal_events(Path(directory)), [])
                self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_rejected_restart_leaves_summary_journal_and_token_unchanged(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": directory, "MAX_MODEL_USD": "1",
            "DUNGENESS_ALLOWED_MODELS": '[["openai","gpt-5.6-sol"]]',
        }):
            runtime = gateway_runtime.Gateway()
            await runtime.client.aclose()
            runtime.ledger.add_model_usd(.5)
            files = [Path(directory) / name for name in ("summary.json", "events.jsonl", ".event-token")]
            before = [path.read_bytes() for path in files]
            for selection, proxy in (({"anthropic": {}}, ""), ({}, "https://invalid.test")):
                with self.subTest(selection=selection, proxy=proxy), patch.dict(os.environ, {
                    "MAX_MODEL_USD": ".25", "DUNGENESS_MODEL_HTTPS_PROXY": proxy,
                }), patch.object(gateway_runtime, "ACCESS_SELECTION", selection):
                    with self.assertRaises(ValueError):
                        gateway_runtime.Gateway()
                    self.assertEqual([path.read_bytes() for path in files], before)

    async def test_admission_reports_the_highest_price_across_allowed_models(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": directory,
            "DUNGENESS_ALLOWED_MODELS": '[["openrouter","anthropic/claude-opus-5.5"],["openai","gpt-6-astra"]]',
        }):
            runtime = gateway_runtime.Gateway()
            await runtime.client.aclose()
            admission = journal_events(Path(directory))[0]["data"]
            self.assertEqual(admission["dearest_call_usd"], 34.6)
            self.assertEqual(admission["headroom_usd"], 138.4)

    def test_the_rule_name_is_published_in_the_runtime_contract(self):
        path = Path(__file__).resolve().parents[3] / "runtime-contract.json"
        capabilities = json.loads(path.read_text())["capabilities"]
        self.assertIn(RULE, capabilities)
        self.assertNotIn("actual-spend-admission-v1", capabilities)
        self.assertEqual(usage.ADMISSION_RULE, RULE)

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

    def test_restart_refuses_invalid_amounts_in_the_admission_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            ledger = usage.UsageLedger(
                "damaged-admission", path, admission_pricing=(1_000_000, 128_000, 1., 4.))
            journal = path / "events.jsonl"
            damaged = json.loads(journal.read_text())
            for field, value in (("headroom_usd", float("inf")), ("spend_cap_usd", 10**400)):
                with self.subTest(field=field):
                    event = {**damaged, "data": {**damaged["data"], field: value}}
                    journal.write_text(json.dumps(event) + "\n")
                    with self.assertRaisesRegex(ValueError, r"events\.jsonl line 1"):
                        usage.UsageLedger(ledger.run_id, path)

    def test_non_finite_admission_pricing_is_refused_before_creating_usage_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage"
            for dearest, headroom in ((float("nan"), 4.), (1., float("inf"))):
                with self.subTest(dearest=dearest, headroom=headroom):
                    with self.assertRaisesRegex(ValueError, "gateway.admission"):
                        usage.UsageLedger(
                            "invalid-pricing", path, admission_pricing=(1_000_000, 128_000, dearest, headroom))
                    self.assertFalse(path.exists())

    def test_restart_recreates_admission_event_after_summary_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            admission_pricing = (1_000_000, 128_000, 1., 4.)
            usage.UsageLedger("admission-interrupted", path, admission_pricing=admission_pricing)
            events = journal_events(path)
            (path / "events.jsonl").unlink()

            usage.UsageLedger("admission-interrupted", path, admission_pricing=admission_pricing)

            restored = journal_events(path)
            self.assertEqual([(event["sequence"], event["kind"]) for event in restored],
                             [(1, "gateway.admission")])
            self.assertEqual(restored[0]["data"], events[0]["data"])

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
                self.assertEqual(events[0]["data"]["zero_cost_call_cap"], 2)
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

    def test_go_or_refuse_decisions_match_the_recorded_trace_for_this_rule_name(self):
        expected = {"actual-spend-admission-v2": [
            "go", "go", "go", "go", "model_concurrency_limit",
            "model_budget_exhausted", "model_budget_exhausted", "model_budget_exhausted",
            "go", "model_accounting_incomplete",
        ]}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "MAX_MODEL_USD": "1", "MAX_MODEL_REQUESTS": "1", "MAX_MODEL_TOKENS": "",
            "DUNGENESS_MAX_PARALLEL_REQUESTS": "2",
        }):
            path = Path(directory)
            ledger = usage.UsageLedger("trace", path)
            decisions = []

            def start(name):
                try:
                    ledger.admit_model(name)
                except usage.BudgetExceeded as stop:
                    decisions.append(stop.code)
                else:
                    decisions.append("go")

            for name in ("first", "second", "third", "fourth", "full"):
                start(name)
            ledger.add_model_usage(billed_tokens=10, normalized_usd=.25, billed_usd=1.01, budget_usd=1.01)
            ledger.finish_model("first", accounted=True)
            start("after-high-bill")
            ledger.add_model_usage(billed_tokens=30, normalized_usd=.75)
            for name in ("second", "third", "fourth"):
                ledger.finish_model(name, accounted=True)
            start("at-cap")
            ledger = usage.UsageLedger("trace", path)
            start("restarted-at-cap")
            ledger = usage.UsageLedger("missing-usage", path / "missing-usage")
            start("before-missing-usage")
            ledger.finish_model("before-missing-usage", accounted=False)
            start("after-missing-usage")
        self.assertIn(usage.ADMISSION_RULE, expected, "Record the trace for the new admission rule name")
        self.assertEqual(decisions, expected[usage.ADMISSION_RULE],
                         "Go-or-refuse decisions changed. Use a new admission rule name.")
