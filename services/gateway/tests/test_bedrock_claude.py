"""Native Bedrock Messages uses the shared Anthropic path; no AWS calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
import test_gateway
import gateway
from gateway_runtime import Gateway
from gateway_pricing import pricing_for_request

PROVIDER = "amazon-bedrock-claude"
MODEL = "us.anthropic.claude-opus-5-5"
PATH = f"/model/{PROVIDER}/v1/messages"
SECRET = "synthetic-bedrock-secret"


class BedrockClaudeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_private_token_never_contacts_provider_or_uses_caller_key(self):
        with tempfile.TemporaryDirectory() as folder:
            credentials = Path(folder) / "credentials.json"
            credentials.write_text("{}")
            credentials.chmod(0o600)
            with patch.dict(os.environ, {
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_CREDENTIALS_FILE": str(credentials),
                "DUNGENESS_ALLOWED_MODELS": json.dumps([[PROVIDER, MODEL]]),
                "AWS_BEARER_TOKEN_BEDROCK": "ambient-token-must-not-be-used",
            }):
                runtime = Gateway()
                await runtime.client.aclose()
                calls = []

                def upstream(request):
                    calls.append(request)
                    return httpx.Response(500)

                runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
                try:
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app),
                                                     base_url="http://gateway") as client:
                            response = await client.post(PATH, headers={"x-api-key": "caller-token"},
                                json={"model": MODEL, "max_tokens": 20,
                                      "messages": [{"role": "user", "content": "test"}]})
                    self.assertGreaterEqual(response.status_code, 400)
                    self.assertEqual(calls, [])
                    self.assertEqual(runtime.ledger.model_inflight, {})
                    self.assertNotIn("ambient-token-must-not-be-used", response.text)
                    self.assertNotIn("caller-token", response.text)
                finally:
                    await runtime.client.aclose()

    async def test_native_tool_history_streaming_and_usage(self):
        usage = {"input_tokens": 100, "cache_read_input_tokens": 20,
                 "cache_creation_input_tokens": 0, "output_tokens": 10}
        body = {
            "model": MODEL, "max_tokens": 64,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
            "messages": [
                {"role": "user", "content": "Solve"},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "Consider the candidate", "signature": "opaque-signature"},
                    {"type": "tool_use", "id": "call_1", "name": "evaluate", "input": {"candidate": "42"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_1", "content": "score: 42"}]},
            ],
            "tools": [{"name": "evaluate", "description": "Evaluate locally",
                       "input_schema": {"type": "object", "properties": {"candidate": {"type": "string"}}}}],
        }
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "TESTBED_USAGE_DIR": folder, "MAX_MODEL_REQUESTS": "10",
            "MAX_MODEL_TOKENS": "100000", "MAX_MODEL_USD": "1",
            "DUNGENESS_ALLOWED_MODELS": json.dumps([[PROVIDER, MODEL]]),
            "AWS_BEARER_TOKEN_BEDROCK": SECRET,
        }):
            runtime = Gateway()
            await runtime.client.aclose()
            calls = []

            def upstream(request):
                calls.append(request)
                self.assertEqual(str(request.url),
                                 "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages")
                self.assertEqual(request.headers["x-api-key"], SECRET)
                self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
                self.assertNotIn("authorization", request.headers)
                payload = json.loads(request.content)
                self.assertEqual(payload, body if len(calls) == 1 else {**body, "stream": True})
                if len(calls) == 1:
                    return httpx.Response(200, json={
                        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL,
                        "content": [{"type": "text", "text": "42"}], "stop_reason": "end_turn",
                        "usage": usage})
                events = [
                    {"type": "message_start", "message": {"usage": {**usage, "output_tokens": 1}}},
                    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "42"}},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 10}},
                    {"type": "message_stop"},
                ]
                wire = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()

                class Fragmented(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        for offset in range(0, len(wire), 7):
                            yield wire[offset:offset + 7]

                return httpx.Response(200, stream=Fragmented(), headers={"content-type": "text/event-stream"})

            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app),
                                                 base_url="http://gateway") as client:
                        for streaming in (False, True):
                            response = await client.post(PATH, json={**body, **({"stream": True} if streaming else {})},
                                headers={"x-api-key": "testbed", "authorization": "Bearer solver-value"})
                            self.assertEqual(response.status_code, 200, response.text)
                            self.assertIn("42", response.text)
                        for override in ({"model": "us.anthropic.claude-opus-5"},
                                         {"tools": [{"type": "web_search_20250305", "name": "web_search"}]}):
                            rejected = await client.post(PATH, json={**body, **override})
                            self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(len(calls), 2)
                events = (Path(folder) / "events.jsonl").read_text()
                self.assertNotIn(SECRET, events)
                receipts = [e["data"] for e in map(json.loads, events.splitlines())
                            if e["kind"] == "model.accounting"]
                self.assertEqual(len(receipts), 2)
                for receipt in receipts:
                    self.assertEqual(receipt["input_tokens"], 120)
                    self.assertEqual(receipt["output_tokens"], 10)
                    self.assertGreater(receipt["normalized_usd"], 0)
                self.assertEqual(receipts[0]["normalized_usd"], receipts[1]["normalized_usd"])
                self.assertEqual(runtime.ledger.model_inflight, {})
            finally:
                await runtime.client.aclose()

    def test_unpriced_aliases_and_endpoint_overrides_are_not_trusted(self):
        from model_access import validate_upstream_settings, credential_requirements
        self.assertEqual(credential_requirements([PROVIDER])["environment"],
                         {"AWS_BEARER_TOKEN_BEDROCK": "TESTBED_AWS_BEARER_TOKEN_BEDROCK"})
        for name in ("us.anthropic.claude-opus-5-5-latest", "custom.claude-opus-5-5"):
            with self.assertRaises(ValueError):
                pricing_for_request(PROVIDER, name)
        with self.assertRaises(ValueError):
            validate_upstream_settings({"BEDROCK_CLAUDE_UPSTREAM_BASE_URL": "https://example.invalid/v1"})

    def test_profile_prefixes_keep_exact_model_identity(self):
        for name in ("anthropic.claude-opus-5-5", "global.anthropic.claude-opus-5-5",
                     "eu.anthropic.claude-opus-5-5", MODEL):
            self.assertEqual(pricing_for_request(PROVIDER, name)["upstream_id"],
                             "anthropic/claude-opus-5.5")
