"""Explicit token caps keep their admission guard; dollars use actual spending."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from test_request_policy import harness, request_body, route
from gateway_usage import BudgetExceeded


class ExplicitTokenCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_temporary_token_pressure_queues_without_reserving_dollars(self):
        with patch.dict(os.environ):
            os.environ.pop("DUNGENESS_BOUNDED_REQUESTS", None)
            async with harness(token_cap=20000) as (client, runtime, _):
                runtime.ledger.usd_limit = .01
                entered, release = [], asyncio.Event()
                async def upstream(request):
                    entered.append(request)
                    await release.wait()
                    return httpx.Response(200, json={'id':'gen-fixture', 'output':[], 'usage':{
                        'input_tokens':10, 'output_tokens':10, 'total_tokens':20, 'cost':.001}})
                await runtime.client.aclose()
                runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
                body = request_body('openrouter', 'responses')
                jobs = [asyncio.create_task(client.post(route('openrouter','responses'), json=body)) for _ in range(2)]
                try:
                    async with asyncio.timeout(3):
                        while len(entered) != 1 or len(runtime.model_waiters) != 1:
                            await asyncio.sleep(.01)
                    self.assertEqual(runtime.ledger.available_model_usd(), .01)
                    self.assertGreater(sum(runtime.ledger.model_token_inflight.values()), 16384)
                    release.set()
                    replies = await asyncio.wait_for(asyncio.gather(*jobs), 3)
                    self.assertEqual([r.status_code for r in replies], [200, 200])
                    self.assertEqual(len(entered), 2)
                    self.assertEqual(runtime.ledger.counts['model_tokens'], 40)
                    self.assertAlmostEqual(runtime.ledger.billed_usd_spent, .002)
                    self.assertAlmostEqual(runtime.ledger.budget_usd_spent, .002)
                    self.assertTrue(all(json.loads(request.content)['max_output_tokens'] == 16384
                                        for request in entered))
                    self.assertFalse(runtime.ledger.model_token_inflight)
                finally:
                    release.set()
                    await asyncio.gather(*jobs, return_exceptions=True)

    async def test_request_larger_than_token_cap_is_correctable_before_dispatch(self):
        with patch.dict(os.environ):
            os.environ.pop("DUNGENESS_BOUNDED_REQUESTS", None)
            async with harness(token_cap=2000) as (client, runtime, calls):
                body = request_body('openrouter', 'responses')
                reply = await client.post(route('openrouter','responses'), json=body)
                self.assertEqual(reply.status_code, 400)
                self.assertEqual(reply.json()['code'], 'model_token_reservation_rejected')
                self.assertEqual(reply.json()['run_action'], 'continue')
                self.assertFalse(reply.json()['retryable'])
                self.assertFalse(calls)
                reply = await client.post(route('openrouter','responses'), json={**body,'max_output_tokens':32})
                self.assertEqual(reply.status_code, 200, reply.text)

    async def test_opaque_history_holds_only_tokens_and_releases_on_settlement(self):
        async with harness() as (_, runtime, __):
            ledger = runtime.ledger
            ledger.limits['model_tokens'] = 100
            ledger.admit_model('opaque', tokens=None)
            self.assertEqual(ledger.model_token_inflight, {'opaque':100})
            self.assertEqual(ledger.model_inflight, {'opaque':0.0})
            with self.assertRaises(BudgetExceeded) as error:
                ledger.admit_model('other', tokens=10)
            self.assertTrue(error.exception.details['retryable'])
            ledger.add_model_usage(billed_tokens=20, normalized_usd=.001)
            ledger.finish_model('opaque', accounted=True)
            ledger.admit_model('other', tokens=10)
            self.assertEqual(ledger.model_token_inflight, {'other':10})
