"""Native Responses configuration, error contracts and accounting; no AWS calls."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
import test_gateway
import gateway
from gateway_runtime import Gateway, pre_generation_rejection
from gateway_models import MODEL_PROVIDERS
from gateway_pricing import pricing_for_request, request_usd

PROVIDER = "amazon-bedrock-runtime"
MODEL = "us.openai.gpt-6-astra"
PATH = f"/model/{PROVIDER}/v1/responses"
# Public, inert fixture used only by MockTransport; never an AWS credential.
DUMMY_ACCESS_VALUE = "synthetic-bedrock-token"
BODY = {"model": MODEL, "input": "Solve", "store": False, "max_output_tokens": 64}
USAGE = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
         "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 10}}
RESULT = {"id": "resp_fixture", "status": "completed", "output": [], "usage": USAGE}
LIMIT = {"error": {"type": "tokens", "code": "rate_limit_exceeded",
                   "message": "synthetic-private-limit", "param": None}}


@asynccontextmanager
async def bedrock(responses, *, credential=True):
    with tempfile.TemporaryDirectory() as tmp:
        credentials = Path(tmp) / "credentials.json"
        credentials.write_text(json.dumps({"AWS_BEARER_TOKEN_BEDROCK": DUMMY_ACCESS_VALUE} if credential else {}))
        credentials.chmod(0o600)
        with patch.dict(os.environ, {
            "TESTBED_RUN_ID": "bedrock-fixture", "TESTBED_USAGE_DIR": tmp,
            "DUNGENESS_CREDENTIALS_FILE": str(credentials),
            "DUNGENESS_ALLOWED_MODELS": json.dumps([[PROVIDER, MODEL]]),
            "MAX_MODEL_USD": "1", "MAX_MODEL_TOKENS": "100000", "MAX_MODEL_REQUESTS": "10",
            "MAX_SEARCHES": "0", "MAX_FETCHES": "0",
        }, clear=True):
            runtime = Gateway()
            await runtime.client.aclose()
            pending = iter(responses)
            calls = []

            def upstream(request):
                calls.append(request)
                return next(pending)

            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app),
                                                 base_url="http://gateway") as client:
                        yield client, runtime, calls, Path(tmp)
            finally:
                await runtime.client.aclose()


class BedrockResponsesTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_streaming_and_tool_history_use_native_endpoint_and_private_auth(self):
        output = [{"type": "reasoning", "id": "rs_fixture", "summary": [],
                   "encrypted_content": "opaque-fixture"},
                  {"type": "function_call", "call_id": "call_fixture", "name": "evaluate", "arguments": "{}"}]
        first = {**RESULT, "output": output}
        wire = ("data: " + json.dumps({"type": "response.completed", "response": RESULT}) + "\n\n").encode()

        class Fragments(httpx.AsyncByteStream):
            async def __aiter__(self):
                for i in range(0, len(wire), 7):
                    yield wire[i:i + 7]

        async with bedrock([httpx.Response(200, json=first), httpx.Response(200,
                stream=Fragments(), headers={"content-type": "text/event-stream"})]) as (client, runtime, calls, root):
            reply = await client.post(PATH, json=BODY, headers={"authorization": "Bearer caller-must-not-be-used"})
            self.assertEqual(reply.json(), first)
            history = [{"role": "user", "content": "Solve"}, *reply.json()["output"],
                       {"type": "function_call_output", "call_id": "call_fixture", "output": "42"}]
            followup = {**BODY, "input": history, "stream": True}
            reply = await client.post(PATH, json=followup)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.content, wire)
            for call in calls:
                self.assertEqual(str(call.url), "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses")
                self.assertEqual(call.headers["authorization"], "Bearer " + DUMMY_ACCESS_VALUE)
            self.assertEqual(json.loads(calls[1].content), followup)
            events = test_gateway.canonical_events(root, "model.accounting")
            self.assertEqual(len(events), 2)
            self.assertGreater(events[0]["normalized_usd"], 0)
            self.assertEqual(events[0]["normalized_usd"], events[1]["normalized_usd"])
            self.assertIsNone(events[0]["billed_usd"])
            self.assertFalse(runtime.ledger.model_accounting_incomplete)
            self.assertNotIn(DUMMY_ACCESS_VALUE, (root / "events.jsonl").read_text())

    async def test_success_rate_limit_success_has_no_hidden_retry_or_lost_charge(self):
        async with bedrock([httpx.Response(200, json=RESULT),
                httpx.Response(429, json=LIMIT, headers={"retry-after": "3"}),
                httpx.Response(200, json=RESULT)]) as (client, runtime, calls, root):
            self.assertEqual((await client.post(PATH, json=BODY)).status_code, 200)
            reply = await client.post(PATH, json=BODY)
            self.assertEqual(reply.json()["error"]["run_action"], "continue")
            self.assertTrue(reply.json()["error"]["retryable"])
            self.assertEqual(reply.headers["retry-after"], "3")
            self.assertNotIn("synthetic-private-limit", reply.text)
            self.assertEqual(len(calls), 2)
            self.assertEqual((await client.post(PATH, json=BODY)).status_code, 200)
            events = test_gateway.canonical_events(root, "model.accounting")
            self.assertEqual(events[1]["normalized_usd"], 0)
            self.assertEqual(events[0]["normalized_usd"], events[2]["normalized_usd"])
            summary = json.loads((root / "summary.json").read_text())
            self.assertAlmostEqual(summary["usage"]["normalized_usd"], events[0]["normalized_usd"] * 2)
            self.assertFalse(runtime.ledger.model_accounting_incomplete)

    async def test_unknown_error_stops_but_does_not_erase_previous_usage(self):
        async with bedrock([httpx.Response(200, json=RESULT), httpx.Response(429,
                json={"error": {"type": "unknown", "message": "unrecognized"}})]) as (client, runtime, calls, root):
            await client.post(PATH, json=BODY)
            reply = await client.post(PATH, json=BODY)
            self.assertEqual(reply.json()["error"]["run_action"], "stop")
            self.assertFalse(reply.json()["error"]["retryable"])
            self.assertEqual((await client.post(PATH, json=BODY)).status_code, 429)
            self.assertEqual(len(calls), 2)
            self.assertTrue(runtime.ledger.model_accounting_incomplete)
            self.assertGreater(test_gateway.canonical_events(root, "model.accounting")[0]["normalized_usd"], 0)

    async def test_missing_credentials_and_forbidden_capabilities_never_contact_provider(self):
        async with bedrock([], credential=False) as (client, _, calls, _):
            reply = await client.post(PATH, json=BODY, headers={"authorization": "Bearer caller-token"})
            self.assertGreaterEqual(reply.status_code, 400)
            self.assertEqual(calls, [])
        async with bedrock([]) as (client, _, calls, _):
            for override in ({"tools": [{"type": "web_search"}]}, {"background": True},
                             {"previous_response_id": "resp_external"}, {"model": "eu.openai.gpt-6-astra"}):
                self.assertEqual((await client.post(PATH, json={**BODY, **override})).status_code, 400)
            self.assertGreaterEqual((await client.get(f"/model/{PROVIDER}/v1/models")).status_code, 400)
            self.assertEqual(calls, [])


class ErrorContractTests(unittest.TestCase):
    def test_route_names_and_usage_parsers_do_not_select_error_contract(self):
        from test_provider_rejections import ERROR
        for contract, error in (("anthropic", ERROR), ("openai", LIMIT)):
            with self.subTest(contract=contract), patch.dict(MODEL_PROVIDERS,
                    {"renamed-fixture": {"error_contract": contract, "usage_parser": "unrelated"}}):
                self.assertEqual(pre_generation_rejection(json.dumps(error).encode(), "application/json", 429,
                                                         "renamed-fixture"), "provider_rate_limited")
            with patch.dict(MODEL_PROVIDERS, {"renamed-fixture": {"usage_parser": contract}}):
                self.assertIsNone(pre_generation_rejection(json.dumps(error).encode(), "application/json", 429,
                                                          "renamed-fixture"))

    def test_openai_unknown_fields_usage_and_non_rejection_statuses_do_not_settle_zero(self):
        for error in ({"error": {"type": "rate_limit_error", "message": "limit"}},
                      {"error": {"type": "rate_limit_error", "message": "limit", "code": None}}):
            self.assertEqual(pre_generation_rejection(json.dumps(error).encode(), "application/json", 429, PROVIDER),
                             "provider_rate_limited")
        for error in ({**LIMIT, "usage": USAGE}, {**LIMIT, "output": []},
                      {"error": {**LIMIT["error"], "usage": USAGE}},
                      {"error": {**LIMIT["error"], "code": "unknown"}},
                      {"error": {**LIMIT["error"], "param": []}}):
            self.assertIsNone(pre_generation_rejection(json.dumps(error).encode(), "application/json", 429, PROVIDER))
        for status, mime in ((200, "application/json"), (500, "application/json"), (429, "text/event-stream")):
            self.assertIsNone(pre_generation_rejection(json.dumps(LIMIT).encode(), mime, status, PROVIDER))
        quota = {"error": {"type": "insufficient_quota", "code": "insufficient_quota", "message": "limit"}}
        self.assertEqual(pre_generation_rejection(json.dumps(quota).encode(), "application/json", 429, PROVIDER),
                         "provider_usage_limit_reached")

    def test_astra_uses_existing_reference_rates_without_expanding_model_identity(self):
        reference = pricing_for_request("openai", "gpt-6-astra")
        bedrock_price = pricing_for_request(PROVIDER, MODEL)
        for inputs in (100, 300000):
            usage = {"input_tokens": inputs, "output_tokens": 20, "cached_input_tokens": 10,
                     "cache_write_input_tokens": 10}
            self.assertEqual(request_usd(usage, reference), request_usd(usage, bedrock_price))
        for name in ("global.openai.gpt-6-astra", "us.openai.gpt-6-astra-latest"):
            with self.assertRaises(ValueError):
                pricing_for_request(PROVIDER, name)
