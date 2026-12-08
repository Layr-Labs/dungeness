import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from gateway_provider_cost import amount, openrouter_charge, response_charge
from gateway_usage import UsageLedger, BudgetExceeded
from test_request_policy import harness, request_body, route


class ProviderCostTests(unittest.TestCase):
    def test_json_sse_and_responses_use_provider_cost_not_reference_price(self):
        for wrapper in (lambda v: v, lambda v: {'response': v}):
            value = wrapper({'id': 'gen-one', 'usage': {'cost': 0.023456789}})
            for body, content_type in [(json.dumps(value).encode(), 'application/json'),
                                       (b'data: '+json.dumps(value).encode()+b'\n\ndata: [DONE]\n', 'text/event-stream')]:
                self.assertEqual(response_charge(body, content_type), ('gen-one', 0.023456789))
        self.assertEqual(amount(0), 0)
        for value in (None, True, -1, 'nan', 'Infinity', {}, 'invalid'):
            self.assertIsNone(amount(value))

    def test_anthropic_stream_id_supports_generation_reconciliation(self):
        events = [{'type': 'message_start', 'message': {
                    'id': 'gen-messages-one', 'usage': {'input_tokens': 100}}},
                  {'type': 'message_delta', 'usage': {'output_tokens': 20}}]
        body = b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events)
        self.assertEqual(response_charge(body, 'text/event-stream'), ('gen-messages-one', None))
        async def run():
            def upstream(request):
                self.assertEqual(request.url.params['id'], 'gen-messages-one')
                return httpx.Response(200, json={'data': {'id': 'gen-messages-one',
                    'model': 'example/model', 'total_cost': 0.0042}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                return await openrouter_charge(client, body, 'text/event-stream',
                    {'authorization': 'Bearer synthetic'}, 'example/model')
        self.assertEqual(asyncio.run(run()), ('gen-messages-one', 0.0042, 'openrouter_generation'))
        events.append({'id': 'gen-different', 'usage': {'cost': 0.0}})
        conflict = b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events)
        self.assertEqual(response_charge(conflict, 'text/event-stream'), (None, None))

    def test_openrouter_header_recovers_charge_when_messages_stream_is_incomplete(self):
        body = b'data: {"type":"message_start","message":{"id":"msg_native","usage":{"input_tokens":26,"output_tokens":8}}}\n\n'
        async def run(identity='gen-header-one', body_id=None):
            calls = []
            def upstream(request):
                calls.append(request.url)
                self.assertEqual(str(request.url), 'https://openrouter.ai/api/v1/generation?id=gen-header-one')
                return httpx.Response(200, json={'data': {'id': 'gen-header-one',
                    'model': 'example/model', 'total_cost': 0.123}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                result = await openrouter_charge(client,
                    body if body_id is None else json.dumps({'id': body_id, 'usage': {'cost': 0}}).encode(),
                    'text/event-stream' if body_id is None else 'application/json',
                    {'authorization': 'Bearer synthetic'}, 'example/model', generation_id=identity)
                return result, len(calls)
        self.assertEqual(asyncio.run(run()), (('gen-header-one', 0.123, 'openrouter_generation'), 1))
        for invalid in ('https://attacker.invalid', 'gen-header-one, gen-other', 'msg_native', ''):
            self.assertEqual(asyncio.run(run(invalid)), ((None, None, 'unavailable'), 0))
        self.assertEqual(asyncio.run(run(body_id='gen-body-different')), ((None, None, 'unavailable'), 0))

    def test_cost_in_response_does_not_query_shared_key_balance(self):
        async def run():
            def upstream(request):
                self.fail('No extra request is needed for a complete cost response')
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                return await openrouter_charge(client, b'{"id":"gen-one","usage":{"cost":0}}',
                                               'application/json', {'authorization': 'Bearer synthetic'}, 'example/model')
        self.assertEqual(asyncio.run(run()), ('gen-one', 0, 'openrouter_usage'))

    def test_reconciliation_uses_only_generation_id_and_checks_model(self):
        async def run(wrong_model=False):
            def upstream(request):
                self.assertEqual(str(request.url), 'https://openrouter.ai/api/v1/generation?id=gen-one')
                self.assertEqual(request.headers['authorization'], 'Bearer synthetic')
                return httpx.Response(200, json={'data': {'id': 'gen-one', 'model': 'wrong' if wrong_model else 'example/model', 'total_cost': 0.125}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                return await openrouter_charge(client, b'{"id":"gen-one"}', 'application/json',
                                               {'authorization': 'Bearer synthetic'}, 'example/model')
        self.assertEqual(asyncio.run(run()), ('gen-one', 0.125, 'openrouter_generation'))
        self.assertEqual(asyncio.run(run(True)), ('gen-one', None, 'unavailable'))
        self.assertEqual(response_charge(b'{"id":"https://attacker.invalid"}', 'application/json'), (None, None))

    def test_parallel_runs_keep_their_own_generation_cost(self):
        async def run():
            async def upstream(request):
                identity = request.url.params['id']
                return httpx.Response(200, json={'data': {'id': identity, 'model': 'example/model',
                                                       'total_cost': {'gen-a': 0.2, 'gen-b': 0.7}[identity]}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                return await asyncio.gather(*(openrouter_charge(client, json.dumps({'id': identity}).encode(),
                    'application/json', {'authorization': 'Bearer same-platform-key'}, 'example/model')
                    for identity in ('gen-a', 'gen-b')))
        self.assertEqual(asyncio.run(run()), [('gen-a', 0.2, 'openrouter_generation'), ('gen-b', 0.7, 'openrouter_generation')])

    def test_a_bill_from_generation_lookup_stops_admission(self):
        async def run():
            async with harness(max_usd="1") as (client, runtime, _):
                body = request_body("openrouter", "responses")
                url = route("openrouter", "responses")

                def upstream(request):
                    if request.method == "GET":
                        self.assertEqual(request.url.params["id"], "gen-fixture")
                        return httpx.Response(200, json={"data": {
                            "id": "gen-fixture", "model": body["model"], "total_cost": 1.01}})
                    return httpx.Response(200, json={"id": "gen-fixture", "output": [], "usage": {"input_tokens": 200}})

                runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
                first = await client.post(url, json=body)
                self.assertEqual(first.status_code, 200, first.text)
                usage = json.loads((runtime.ledger.directory / "summary.json").read_text())["usage"]
                self.assertEqual(usage["normalized_usd"], .001)
                self.assertEqual(usage["billed_usd"], 1.01)
                self.assertEqual(usage["budget_usd"], 1.01)
                second = await client.post(url, json=body)
                self.assertEqual(second.status_code, 429, second.text)
                self.assertEqual(second.json()["code"], "model_budget_exhausted")
        asyncio.run(run())

    def test_a_known_bill_stops_admission_for_a_pinned_provider(self):
        asyncio.run(self.check_spend_cutoff(1.01, 200, .001))

    def test_list_price_stops_admission_when_the_provider_bill_is_lower(self):
        asyncio.run(self.check_spend_cutoff(.001, 200_000, 1.0))

    async def check_spend_cutoff(self, billed_usd, prompt_tokens, normalized_usd):
        async with harness(max_usd="1") as (client, runtime, _):
            routing = {"only": ["priciest"], "allow_fallbacks": False}
            body = {**request_body("openrouter", "chat/completions"), "provider": routing}
            url = route("openrouter", "chat/completions")

            def upstream(request):
                self.assertEqual(json.loads(request.content)["provider"], routing)
                return httpx.Response(200, json={"id": "gen-fixture", "choices": [], "usage": {
                    "prompt_tokens": prompt_tokens, "completion_tokens": 0, "cost": billed_usd}})

            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            first = await client.post(url, json=body)
            self.assertEqual(first.status_code, 200, first.text)
            second = await client.post(url, json=body)
            self.assertEqual(second.status_code, 429, second.text)
            self.assertEqual(second.json()["code"], "model_budget_exhausted")
            status = (await client.get("/status")).json()
            self.assertEqual(status["usage"]["normalized_usd"], normalized_usd)
            self.assertEqual(status["usage"]["billed_usd"], billed_usd)
            self.assertEqual(status["usage"]["budget_usd"], billed_usd)
            self.assertEqual(status["remaining"]["budget_usd"], 0.0)
            replaced = UsageLedger(runtime.run_id, runtime.ledger.directory)
            self.assertEqual(replaced.status()["remaining"]["budget_usd"], 0.0)
            with self.assertRaises(BudgetExceeded) as stop:
                replaced.admit_model("after-restart")
            self.assertEqual(stop.exception.code, "model_budget_exhausted")

    def test_a_missing_budget_debit_still_stops_ledger_admission(self):
        env = {'MAX_SEARCHES': '0', 'MAX_FETCHES': '0', 'MAX_MODEL_REQUESTS': '100',
               'MAX_MODEL_TOKENS': '', 'MAX_MODEL_USD': '1'}
        with patch.dict(os.environ, env), tempfile.TemporaryDirectory() as directory:
            ledger = UsageLedger("unknown", Path(directory))
            ledger.admit_model('first')
            ledger.add_model_usage(billed_tokens=3, normalized_usd=0.001,
                                   billed_usd=None, budget_usd=None)
            ledger.finish_model('first', accounted=False)
            with self.assertRaises(BudgetExceeded) as stop:
                ledger.admit_model('second')
            self.assertEqual(stop.exception.code, 'model_accounting_incomplete')
            usage = json.loads((ledger.directory/'summary.json').read_text())['usage']
            self.assertEqual(usage['normalized_usd'], 0.001)
            self.assertIsNone(usage['billed_usd'])
