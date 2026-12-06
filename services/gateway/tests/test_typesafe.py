"""Native Jev and ChatGPT in one ledger; synthetic responses, no paid calls."""
import asyncio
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
from gateway_runtime import Gateway, MODEL_PROVIDERS, pre_generation_rejection
from gateway_typesafe import extract_usage
from gateway_request_policy import validate_model_request

MODEL = "jev-1.14.0"
PATH = "/model/typesafe/v1/systemone"
BODY = {"model": MODEL, "state": {"candidate": "42", "type": "image", "tools": ["ordinary data"]},
        "questions": {
            "correct": {"type": "noul", "instructions": "Is the candidate forty-two?"},
            "action": {"type": "choice", "criteria": {"keep": None, "revise": "Needs work"}},
            "quality": {"type": "score", "criteria": ["Incorrect", {"description": "Correct"}]},
        }}
RESULT = {"model": MODEL, "answers": {
    "correct": {"type": "noul", "noul": 0.99},
    "action": {"type": "choice", "choice": "keep", "confidence": 0.9,
               "probabilities": {"keep": 0.99, "revise": 0.01}},
    "quality": {"type": "score", "score": 0.99, "confidence": 0.9,
                "probabilities": {"0": 0.01, "1": 0.99}},
}, "usage": {"input_tokens": 120, "output_tokens": 12}}
CHAT_PATH = "/model/chatgpt/v1/responses"
CHAT_BODY = {"model": "gpt-6-astra", "input": "Improve the candidate", "max_output_tokens": 32,
             "store": False}
CHAT_RESULT = {"status": "completed", "output": [], "usage": {
    "input_tokens": 10, "output_tokens": 0, "total_tokens": 10}}


@asynccontextmanager
async def mixed_gateway(responder=None, *, credential=True):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        credentials = root / "private.json"
        credentials.write_text(json.dumps({"TYPESAFE_API_KEY": "synthetic-typesafe-secret"} if credential else {}))
        credentials.chmod(0o600)
        auth = root / "auth.json"
        auth.write_text(json.dumps({"tokens": {
            "access_token": "synthetic-chatgpt-secret", "account_id": "synthetic-account"}}))
        auth.chmod(0o600)
        with patch.dict(os.environ, {
            "TESTBED_RUN_ID": "mixed-jev-test", "TESTBED_USAGE_DIR": str(root),
            "DUNGENESS_CREDENTIALS_FILE": str(credentials), "DUNGENESS_CHATGPT_AUTH_FILE": str(auth),
            "DUNGENESS_ALLOWED_MODELS": json.dumps([["typesafe", MODEL], ["openai-chatgpt", "gpt-6-astra"]]),
            "DUNGENESS_BOUNDED_REQUESTS": "1", "DUNGENESS_MAX_PARALLEL_REQUESTS": "4",
            "MAX_MODEL_USD": "1", "MAX_MODEL_TOKENS": "100000", "MAX_MODEL_REQUESTS": "20",
            "MAX_SEARCHES": "0", "MAX_FETCHES": "0",
        }, clear=True):
            runtime = Gateway()
            await runtime.client.aclose()
            calls = []

            async def upstream(request):
                calls.append(request)
                if responder:
                    return await responder(request)
                return httpx.Response(200, json=RESULT if request.url.host == "api.typesafe.ai" else CHAT_RESULT)

            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app),
                                                 base_url="http://gateway") as client:
                        yield client, runtime, calls, root
            finally:
                await runtime.client.aclose()
                runtime.ledger.close()


class TypeSafeTests(unittest.IsolatedAsyncioTestCase):
    async def test_null_instructions_are_forwarded_for_all_question_types(self):
        questions = {name: {**question, "instructions": None}
                     for name, question in BODY["questions"].items()}
        questions["correct"]["criteria"] = {"true": "The candidate is forty-two"}
        body = {**BODY, "questions": questions}
        async with mixed_gateway() as (client, _, calls, _):
            reply = await client.post(PATH, json=body)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json(), RESULT)
            self.assertEqual(len(calls), 1)
            self.assertEqual(json.loads(calls[0].content), body)

    async def test_mixed_model_flow_authentication_native_body_and_shared_budget(self):
        async with mixed_gateway() as (client, runtime, calls, root):
            reply = await client.post(PATH, json=BODY, headers={"authorization": "Bearer testbed"})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json(), RESULT)
            self.assertEqual(json.loads(calls[0].content), BODY)  # No max_tokens injection.
            self.assertEqual(str(calls[0].url), "https://api.typesafe.ai/v1/systemone")
            self.assertEqual(calls[0].headers["authorization"], "Bearer synthetic-typesafe-secret")
            self.assertNotIn("chatgpt-account-id", calls[0].headers)
            # The harness decides to call the coding model using Jev's decision.
            reply = await client.post(CHAT_PATH, json={**CHAT_BODY, "input": json.dumps(reply.json()["answers"])})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(str(calls[1].url), "https://chatgpt.com/backend-api/codex/responses")
            self.assertEqual(calls[1].headers["authorization"], "Bearer synthetic-chatgpt-secret")
            self.assertEqual(calls[1].headers["chatgpt-account-id"], "synthetic-account")
            events = test_gateway.canonical_events(root, "model.accounting")
            self.assertEqual([e["provider"] for e in events], ["typesafe", "openai-chatgpt"])
            self.assertAlmostEqual(events[0]["normalized_usd"], 120 * 0.042 / 1e6)
            self.assertEqual(events[0]["output_tokens"], 12)  # Recorded, but not charged.
            self.assertTrue(all(e["billed_usd"] is None for e in events))
            self.assertAlmostEqual(runtime.ledger.budget_usd_spent, sum(e["normalized_usd"] for e in events))
            self.assertFalse(runtime.ledger.model_accounting_incomplete)
            self.assertFalse(runtime.ledger.model_inflight)
            logs = (root / "events.jsonl").read_text()
            for secret in ("synthetic-typesafe-secret", "synthetic-chatgpt-secret", "synthetic-account"):
                self.assertNotIn(secret, logs)
            runtime.ledger.usd_limit = runtime.ledger.budget_usd_spent
            for path, body in ((PATH, BODY), (CHAT_PATH, CHAT_BODY)):
                self.assertEqual((await client.post(path, json=body)).status_code, 429)
            self.assertEqual(len(calls), 2)

    async def test_invalid_undeclared_and_experimental_requests_never_leave_gateway(self):
        async with mixed_gateway() as (client, _, calls, _):
            for changed in ({"stream": True}, {"max_tokens": 10}, {"assets": {}},
                            {"tools": []}, {"model": "jev-latest"}, {"model": "jev-1.13.0"},
                            {"questions": {"x": {"type": "box"}}}, {"questions": {}}):
                with self.subTest(changed=changed):
                    self.assertEqual((await client.post(PATH, json={**BODY, **changed})).status_code, 400)
            for header in ("TypeSafe-Danger-Zone-Images", "TypeSafe-Danger-Zone-Long-Context"):
                self.assertEqual((await client.post(PATH, json=BODY, headers={header: "true"})).status_code, 400)
            self.assertEqual((await client.post(PATH + "?model=jev-latest", json=BODY)).status_code, 400)
            self.assertEqual((await client.get(PATH)).status_code, 400)
            self.assertEqual((await client.post("/model/typesafe/v1/responses", json=CHAT_BODY)).status_code, 404)
            self.assertEqual(calls, [])
        async with mixed_gateway(credential=False) as (client, _, calls, _):
            self.assertEqual((await client.post(PATH, json=BODY)).status_code, 400)
            self.assertEqual(calls, [])

    async def test_missing_receipt_or_unknown_provider_error_stops_both_routes(self):
        for response in (httpx.Response(200, json={"model": MODEL, "answers": {}}),
                         httpx.Response(500, json={"message": "failed"}),
                         httpx.Response(529, json={"unknown": "overloaded"}),
                         httpx.Response(429, json={"message": "limited", "usage": None}),
                         httpx.Response(429, json={"message": "limited", "answers": {}}),
                         httpx.Response(429, content=b'{"message":', headers={"content-type": "application/json"}),
                         httpx.Response(529, text="overloaded")):
            async def respond(_request):
                return response
            async with mixed_gateway(respond) as (client, runtime, calls, _):
                await client.post(PATH, json=BODY)
                self.assertTrue(runtime.ledger.model_accounting_incomplete)
                self.assertFalse(runtime.ledger.model_inflight)
                self.assertEqual((await client.post(CHAT_PATH, json=CHAT_BODY)).status_code, 429)
                self.assertEqual(len(calls), 1)  # No hidden retry.

    async def test_rate_limit_and_overload_release_reservation_and_preserve_charges(self):
        for status in (429, 529):
            for envelope in ({"message": "private upstream detail"},
                             {"error": "private upstream detail"},
                             {"detail": {"message": "private upstream detail"}}):
                attempts = 0
                async def respond(request):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 2:
                        return httpx.Response(status, json=envelope, headers={"retry-after": "12"})
                    return httpx.Response(200, json=RESULT if request.url.host == "api.typesafe.ai" else CHAT_RESULT)
                with self.subTest(status=status, envelope=envelope):
                    async with mixed_gateway(respond) as (client, runtime, calls, root):
                        self.assertEqual((await client.post(PATH, json=BODY)).status_code, 200)
                        spent = runtime.ledger.budget_usd_spent
                        reply = await client.post(PATH, json=BODY)
                        self.assertEqual(reply.status_code, status)
                        error = reply.json()["error"]
                        self.assertEqual(error["run_action"], "continue")
                        self.assertTrue(error["retryable"])
                        self.assertTrue(error["accounting_complete"])
                        self.assertTrue(error["upstream_request_sent"])
                        self.assertEqual(reply.headers["x-should-retry"], "true")
                        self.assertEqual(reply.headers["retry-after"], "12")
                        self.assertNotIn("private upstream detail", reply.text)
                        self.assertEqual(len(calls), 2)  # Harness owns any retry.
                        self.assertEqual(runtime.ledger.budget_usd_spent, spent)
                        self.assertFalse(runtime.ledger.model_inflight)
                        self.assertFalse(runtime.ledger.model_accounting_incomplete)
                        events = test_gateway.canonical_events(root, "model.accounting")
                        self.assertEqual(events[-1]["normalized_usd"], 0)
                        for path, body in ((CHAT_PATH, CHAT_BODY), (PATH, BODY)):
                            self.assertEqual((await client.post(path, json=body)).status_code, 200)
                        self.assertEqual(len(calls), 4)
                        self.assertGreater(runtime.ledger.budget_usd_spent, spent)

    async def test_error_with_usage_still_charges_tokens(self):
        async def respond(_request):
            return httpx.Response(429, json={"message": "limited", "usage": RESULT["usage"]})
        async with mixed_gateway(respond) as (client, runtime, calls, _):
            reply = await client.post(PATH, json=BODY)
            self.assertTrue(reply.json()["error"]["accounting_complete"])
            self.assertAlmostEqual(runtime.ledger.budget_usd_spent, 120 * 0.042 / 1e6)
            self.assertEqual(len(calls), 1)

    async def test_interrupted_error_is_not_a_zero_cost_rejection(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"message":"rate limited"}'
                raise httpx.ReadError("synthetic interruption")
        async def respond(_request):
            return httpx.Response(429, stream=Interrupted(), headers={"content-type": "application/json"})
        async with mixed_gateway(respond) as (client, runtime, calls, _):
            reply = await client.post(PATH, json=BODY)
            self.assertEqual(reply.json()["diagnostic"]["run_action"], "stop")
            self.assertTrue(runtime.ledger.model_accounting_incomplete)
            self.assertEqual((await client.post(CHAT_PATH, json=CHAT_BODY)).status_code, 429)
            self.assertEqual(len(calls), 1)

    async def test_sub_microdollar_usage_is_not_rounded_to_free(self):
        async def respond(_request):
            return httpx.Response(200, json={**RESULT, "usage": {"input_tokens": 1, "output_tokens": 12}})
        async with mixed_gateway(respond) as (client, runtime, _, root):
            await client.post(PATH, json=BODY)
            self.assertAlmostEqual(runtime.ledger.budget_usd_spent, 0.000000042, places=12)
            self.assertEqual(test_gateway.canonical_events(root, "model.accounting")[0]["normalized_usd"],
                             0.000000042)

    async def test_typed_decisions_and_chat_share_simultaneous_slots(self):
        started, finish = asyncio.Event(), asyncio.Event()
        async def respond(request):
            if request.url.host == "api.typesafe.ai":
                started.set()
                await finish.wait()
                return httpx.Response(200, json=RESULT)
            return httpx.Response(200, json=CHAT_RESULT)
        async with mixed_gateway(respond) as (client, runtime, calls, _):
            runtime.ledger.limits["model_tokens"] = None
            pending = asyncio.create_task(client.post(PATH, json=BODY))
            try:
                await asyncio.wait_for(started.wait(), 5)
                self.assertEqual((await client.post(CHAT_PATH, json=CHAT_BODY)).status_code, 200)
                self.assertEqual(len(calls), 2)
            finally:
                finish.set()
                reply = await pending
            self.assertEqual(reply.status_code, 200)
            self.assertEqual((await client.post(CHAT_PATH, json=CHAT_BODY)).status_code, 200)


class TypeSafeValidationTests(unittest.TestCase):
    def test_error_contract_is_explicit_not_inferred_from_route_or_parser(self):
        body = b'{"message":"rate limited"}'
        for status in (429, 529):
            with patch.dict(MODEL_PROVIDERS, {"renamed": {"error_contract": "typesafe"},
                                             "typesafe": {"usage_parser": "typesafe"}}):
                self.assertIsNotNone(pre_generation_rejection(body, "application/json", status, "renamed"))
                self.assertIsNone(pre_generation_rejection(body, "application/json", status, "typesafe"))
        for body in (b'{}', b'null', b'[]', b'{"message":null}', b'{"message":""}',
                     b'{"message":"limited","output":[]}', b'{"error":{"message":"limited","usage":{}}}'):
            self.assertIsNone(pre_generation_rejection(body, "application/json", 429, "typesafe"))

    def test_data_is_opaque_but_numbers_and_nesting_are_bounded(self):
        validate_model_request("typesafe", "systemone", BODY)
        nested = "data"
        for _ in range(66):
            nested = [nested]
        for state in (None, 1, {"x": float("nan")}, [float("inf")], nested):
            with self.subTest(state_type=type(state)), self.assertRaises(ValueError):
                validate_model_request("typesafe", "systemone", {**BODY, "state": state})
        for question in ({"type": "score", "criteria": ["one"]},
                         {"type": "noul", "criteria": {"wrong": "key"}},
                         {"type": "choice", "criteria": {"a": 123}},
                         {"type": "noul", "callback_url": "https://untrusted.invalid"}):
            with self.subTest(question=question), self.assertRaises(ValueError):
                validate_model_request("typesafe", "systemone", {**BODY, "questions": {"q": question}})

    def test_usage_requires_both_nonnegative_integer_counters(self):
        self.assertEqual(extract_usage(json.dumps(RESULT).encode(), "application/json")["total_tokens"], 132)
        for raw in (None, {}, {"input_tokens": 1}, {"input_tokens": True, "output_tokens": 1},
                    {"input_tokens": -1, "output_tokens": 1}, {"input_tokens": "1", "output_tokens": 1},
                    {"input_tokens": 1, "output_tokens": 1.5}, {"input_tokens": 2**54, "output_tokens": 1}):
            self.assertEqual(extract_usage(json.dumps({**RESULT, "usage": raw}).encode(), "application/json"), {})
        for body, mime in ((b"null", "application/json"), (b"{", "application/json"),
                           (json.dumps(RESULT).encode(), "text/event-stream")):
            self.assertEqual(extract_usage(body, mime), {})
