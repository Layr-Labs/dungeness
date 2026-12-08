"""Shared actual-spend admission, exercised through the real gateway HTTP app."""
import asyncio
import json
import unittest

import httpx
from starlette.requests import Request

from gateway_usage import UsageLedger, BudgetExceeded
from gateway_reservations import bounded_request
from test_request_policy import harness, request_body, route


class ActualSpendAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def until(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(.005)

    async def mock(self, runtime, callback):
        await runtime.client.aclose()
        runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(callback))

    async def test_ten_agents_share_four_simultaneous_calls_without_false_budget_refusals(self):
        async with harness(max_usd="20") as (client, runtime, _):
            runtime.ledger.usd_spent = runtime.ledger.budget_usd_spent = 10.034591
            runtime.allowed_models.add(('openrouter', 'anthropic/claude-opus-5.5'))
            body = {'model': 'anthropic/claude-opus-5.5', 'max_tokens': 32000,
                    'messages': [{'role': 'user', 'content': 'synthetic cached history '}]}
            # Match the production request's serialized byte count, never copy its content.
            body['messages'][0]['content'] += 'x' * (1135303 - len(json.dumps(body, separators=(',', ':')).encode()))
            rates = {'input_per_mtok': 4, 'cached_read_per_mtok': .2,
                     'cache_write_per_mtok': 5, 'cache_write_1h_per_mtok': 8, 'output_per_mtok': 20}
            _, _, old_reservation = bounded_request(body, 'messages', rates)
            self.assertAlmostEqual(old_reservation, 9.730616)
            self.assertLess(20 - 10.034591 - old_reservation, 1.130168)
            entered, active, maximum = [], 0, 0
            release = asyncio.Event()
            async def upstream(request):
                nonlocal active, maximum
                entered.append(request)
                active += 1
                maximum = max(maximum, active)
                try:
                    await release.wait()
                    await asyncio.sleep(.01)
                    return httpx.Response(200, json={'id':'gen-synthetic', 'type':'message', 'content':[],
                        'model':body['model'], 'usage': {'input_tokens':867, 'cache_read_input_tokens':324806,
                        'output_tokens':1023, 'cost':.0897302}})
                finally:
                    active -= 1
            await self.mock(runtime, upstream)
            jobs = [asyncio.create_task(client.post('/model/openrouter/v1/messages', json=body)) for _ in range(10)]
            try:
                await self.until(lambda: len(entered) == 4 and len(runtime.model_waiters) == 6)
                self.assertEqual(runtime.ledger.counts['model_requests'], 4)
                release.set()
                replies = await asyncio.wait_for(asyncio.gather(*jobs), 5)
            finally:
                release.set()
                await asyncio.gather(*jobs, return_exceptions=True)
            self.assertEqual([r.status_code for r in replies], [200]*10)
            self.assertEqual(maximum, 4)
            self.assertAlmostEqual(runtime.ledger.usd_spent, 10.923481)
            self.assertAlmostEqual(runtime.ledger.billed_usd_spent, .897302)
            self.assertAlmostEqual(runtime.ledger.budget_usd_spent, 10.034591 + .897302)
            self.assertEqual(runtime.ledger.counts['model_requests'], 10)
            self.assertFalse(runtime.ledger.model_inflight)
            self.assertFalse(runtime.model_waiters)
            # The real run's last $0.59 could not fit its $0.607 estimate. It now
            # admits the call and accounts the receipt.
            runtime.ledger.usd_spent = runtime.ledger.budget_usd_spent = 19.4098702
            reply = await client.post('/model/openrouter/v1/messages', json=body)
            self.assertEqual(reply.status_code, 200, reply.text)

    async def test_queued_requests_recheck_spend_and_record_all_inflight_overrun(self):
        for input_tokens, list_price_spend, list_price_overrun in ((200, .004, 0), (20000, .4, .15)):
            with self.subTest(input_tokens=input_tokens):
                await self.check_queued_requests_after_spend_cap(input_tokens, list_price_spend, list_price_overrun)

    async def check_queued_requests_after_spend_cap(self, input_tokens, list_price_spend, list_price_overrun):
        async with harness(max_usd=".25") as (client, runtime, _):
            release = asyncio.Event()
            entered = []

            async def upstream(request):
                entered.append(request)
                await release.wait()
                return httpx.Response(200, json={'id': 'gen-synthetic', 'output': [],
                    'usage': {'input_tokens': input_tokens, 'cost': .1}})

            await self.mock(runtime, upstream)
            body = request_body('openrouter', 'responses')
            jobs = [asyncio.create_task(client.post(route('openrouter', 'responses'), json=body)) for _ in range(10)]
            try:
                await self.until(lambda: len(entered) == 4 and len(runtime.model_waiters) == 6)
                release.set()
                replies = await asyncio.wait_for(asyncio.gather(*jobs), 5)
            finally:
                release.set()
                await asyncio.gather(*jobs, return_exceptions=True)
            self.assertEqual(len(entered), 4)
            self.assertEqual([reply.status_code for reply in replies[:4]], [200] * 4)
            self.assertAlmostEqual(runtime.ledger.usd_spent, list_price_spend)
            self.assertAlmostEqual(runtime.ledger.budget_usd_spent, .4)
            self.assertAlmostEqual(runtime.ledger.billed_usd_spent, .4)
            for reply in replies[4:]:
                self.assertEqual(reply.status_code, 429)
                self.assertEqual(reply.json()['code'], 'model_budget_exhausted')
                self.assertEqual(reply.json()['run_action'], 'stop')
                self.assertFalse(reply.json()['retryable'])
                self.assertEqual(reply.headers['x-should-retry'], 'false')
                self.assertFalse(reply.json()['diagnostic']['upstream_request_sent'])
            self.assertFalse(runtime.ledger.model_inflight)
            summary = runtime.ledger.directory / 'summary.json'
            admission = json.loads(summary.read_text())['admission']
            self.assertEqual(admission['spend_cap_usd'], .25)
            self.assertEqual(admission['overrun_usd'], list_price_overrun)
            replaced = UsageLedger(runtime.run_id, runtime.ledger.directory)
            self.assertAlmostEqual(replaced.usd_spent, list_price_spend)
            self.assertAlmostEqual(replaced.budget_usd_spent, .4)
            self.assertEqual(json.loads(summary.read_text())['admission'], admission)
            with self.assertRaises(BudgetExceeded) as stop:
                replaced.admit_model('after-restart')
            self.assertEqual(stop.exception.code, 'model_budget_exhausted')

    async def test_queue_timeout_and_full_are_retryable_without_charges(self):
        async with harness() as (client, runtime, calls):
            runtime.ledger.max_parallel_requests = 1
            runtime.model_queue_limit = 1
            runtime.model_queue_timeout_seconds = .15
            runtime.ledger.admit_model('active')
            body = request_body('openrouter', 'responses')
            waiting = asyncio.create_task(client.post(route('openrouter','responses'), json=body))
            await self.until(lambda: len(runtime.model_waiters) == 1)
            full = await client.post(route('openrouter','responses'), json=body)
            timed = await waiting
            for reply, code in [(full, 'model_queue_full'), (timed, 'model_concurrency_limit')]:
                self.assertEqual(reply.status_code, 429)
                self.assertEqual(reply.json()['code'], code)
                self.assertEqual(reply.json()['action'], 'retry_with_backoff')
                self.assertEqual(reply.json()['run_action'], 'continue')
                self.assertTrue(reply.json()['retryable'])
                self.assertEqual(reply.headers['retry-after'], '1')
                self.assertFalse(reply.json()['diagnostic']['upstream_request_sent'])
            self.assertEqual(runtime.ledger.counts['model_requests'], 1)
            self.assertEqual(runtime.ledger.budget_usd_spent, 0)
            self.assertFalse(calls)
            runtime.ledger.finish_model('active', accounted=True)
            self.assertEqual((await client.post(route('openrouter','responses'), json=body)).status_code, 200)

    async def test_waiters_cancel_disconnect_or_stop_without_admission(self):
        for outcome in ('cancel', 'disconnect', 'accounting', 'shutdown'):
            with self.subTest(outcome=outcome):
                async with harness() as (_, runtime, calls):
                    runtime.ledger.max_parallel_requests = 1
                    runtime.ledger.admit_model('active')
                    disconnected = False
                    async def receive():
                        return {'type':'http.disconnect'} if disconnected else {'type':'http.request', 'body':b''}
                    request = Request({'type':'http', 'method':'POST'}, receive)
                    request.state.request_id = 'waiting'
                    job = asyncio.create_task(runtime.wait_for_model_slot(request))
                    await self.until(lambda: bool(runtime.model_waiters))
                    if outcome == 'cancel':
                        job.cancel()
                        with self.assertRaises(asyncio.CancelledError): await job
                    else:
                        if outcome == 'disconnect': disconnected = True
                        elif outcome == 'accounting': runtime.ledger.finish_model('active', accounted=False)
                        else: runtime.stopping = True
                        with self.assertRaises(BudgetExceeded) as error: await job
                        self.assertEqual(error.exception.code, {'disconnect':'model_request_cancelled',
                            'accounting':'model_accounting_incomplete','shutdown':'gateway_cancelled'}[outcome])
                    self.assertFalse(runtime.model_waiters)
                    self.assertEqual(runtime.ledger.counts['model_requests'], 1)
                    self.assertNotIn('waiting', runtime.ledger.model_inflight)
                    self.assertFalse(calls)

    async def test_restart_with_zero_cost_inflight_markers_blocks_until_accounting_is_known(self):
        async with harness() as (_, runtime, __):
            runtime.ledger.admit_model('pending')
            self.assertEqual(runtime.ledger.model_inflight, {'pending':0.0})
            replaced = UsageLedger(runtime.run_id, runtime.ledger.directory)
            with self.assertRaises(BudgetExceeded) as error:
                replaced.admit_model('new')
            self.assertEqual(error.exception.code, 'model_accounting_incomplete')

    async def test_zero_budget_and_invalid_requests_never_reach_provider(self):
        async with harness() as (client, runtime, calls):
            body = request_body('openrouter', 'responses')
            for bad in ({**body,'tools':[{'type':'web_search'}]}, {**body,'model':'unauthorized'}):
                self.assertEqual((await client.post(route('openrouter','responses'),json=bad)).status_code,400)
            runtime.ledger.usd_limit = 0
            reply = await client.post(route('openrouter','responses'),json=body)
            self.assertEqual(reply.json()['code'],'model_budget_exhausted')
            self.assertFalse(calls)
            self.assertEqual(runtime.ledger.counts['model_requests'],0)
