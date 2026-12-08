import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import test_gateway
from gateway_reservations import bounded_request
from gateway_usage import UsageLedger, BudgetExceeded
from test_request_policy import harness, request_body, route

RATES = {'input_per_mtok': 2, 'cached_read_per_mtok': .5, 'output_per_mtok': 10}


class ReservationTests(unittest.TestCase):
    def test_dollar_only_run_forwards_missing_and_large_output_limits_whatever_the_launcher_asks(self):
        async def run():
            for slots, requests, bounded, ceiling in (
                ('4', '500', '0', '65536'),
                ('4', '1000', '1', '65536'),
                ('1', '1', '1', '1'),
                ('16', '', '', '1048576'),
            ):
                with self.subTest(slots=slots, requests=requests, bounded=bounded, ceiling=ceiling), patch.dict(
                    os.environ, {'DUNGENESS_MAX_PARALLEL_REQUESTS': slots, 'DUNGENESS_BOUNDED_REQUESTS': bounded,
                                 'DUNGENESS_MAX_OUTPUT_TOKENS': ceiling},
                ):
                    async with harness(max_requests=requests) as (client, runtime, calls):
                        self.assertEqual(runtime.ledger.max_parallel_requests, 4)
                        body = request_body('openrouter', 'responses')
                        for payload in (body, {**body, 'max_output_tokens': 131072}):
                            reply = await client.post(route('openrouter', 'responses'), json=payload)
                            self.assertEqual(reply.status_code, 200, reply.text)
                            self.assertEqual(calls[-1][1], payload)
                        reply = await client.post(route('openrouter', 'responses'),
                            json={**body, 'tools':[{'type':'web_search'}]})
                        self.assertEqual(reply.status_code, 400)
                        self.assertEqual(len(calls), 2)
                        runtime.ledger.usd_limit = runtime.ledger.budget_usd_spent
                        reply = await client.post(route('openrouter', 'responses'), json=body)
                        self.assertEqual(reply.json()['code'], 'model_budget_exhausted')
        asyncio.run(run())

    def test_legacy_reservation_setting_does_not_hold_unspent_budget(self):
        async def run():
            with patch.dict(os.environ, {'DUNGENESS_BOUNDED_REQUESTS': '1', 'DUNGENESS_REQUEST_RESERVATION_USD':'100'}):
                async with harness() as (client, runtime, calls):
                    runtime.ledger.usd_limit = 1
                    runtime.ledger.admit_model('active')
                    body = request_body('openrouter', 'responses')
                    reply = await client.post(route('openrouter', 'responses'), json=body)
                    self.assertEqual(reply.status_code, 200, reply.text)
                    self.assertEqual(len(calls), 1)
                    runtime.ledger.finish_model('active', accounted=True)
        asyncio.run(run())

    def test_offline_validator_covers_field_policy_and_output_reservations(self):
        from gateway_reservations import validate_generation, OutputLimitError
        payload = {'model': 'claude-opus-5-5', 'messages': [{'role': 'user', 'content': 'Synthetic probe'}], 'max_tokens': 64000}
        body, _, _ = validate_generation('claude-subscription', 'messages', payload, RATES)
        self.assertEqual(body['max_tokens'], 64000)
        with self.assertRaises(OutputLimitError):
            validate_generation('claude-subscription', 'messages', {**payload, 'max_tokens': 128000}, RATES)
        with self.assertRaises(ValueError):
            validate_generation('claude-subscription', 'messages', {**payload, 'unknown_control': True}, RATES)

    def test_zero_input_pricing_still_reserves_tokens(self):
        for output in (0, 10):
            with self.subTest(output=output):
                _, tokens, usd = bounded_request({'model':'example','input':'hello'}, 'responses',
                    {'input_per_mtok':0,'cached_read_per_mtok':0,'output_per_mtok':output})
                self.assertGreater(tokens, 16384)
                self.assertEqual(usd, 16384*output/1e6)

    def test_limit_and_explicit_history_required(self):
        from gateway_reservations import validate_generation
        with self.assertRaisesRegex(ValueError, 'one generated completion'):
            validate_generation('openrouter', 'chat/completions',
                                {'model': 'example', 'messages': [], 'n': 2}, RATES)
        for payload in ({'max_output_tokens': 65537}, {'max_output_tokens': True},
                        {'max_tokens': 8}, {'max_tokens': 8, 'max_completion_tokens': 9}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                bounded_request({'model': 'example', **payload}, 'responses', RATES)
        body, tokens, usd = bounded_request({'model': 'example', 'input': 'hello'}, 'responses', RATES)
        self.assertEqual(body['max_output_tokens'], 16384)
        self.assertGreater(tokens, 16384)
        self.assertGreater(usd, .16)

    def test_opaque_history_is_preserved_without_exclusive_cost_reservation(self):
        from gateway_reservations import prepare_generation
        payload = {'model': 'example', 'input': [{'type': 'reasoning', 'encrypted_content': 'opaque'}]}
        body = prepare_generation(payload, 'responses')
        self.assertEqual(body['input'], payload['input'])
        self.assertEqual(body['max_output_tokens'], 16384)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'MAX_MODEL_REQUESTS':'100', 'MAX_MODEL_TOKENS':'100', 'MAX_MODEL_USD':'1'}):
            ledger = UsageLedger('test', Path(tmp))
            ledger.admit_model('visible')
            ledger.admit_model('opaque')
            self.assertEqual(ledger.available_model_usd(), 1)
            ledger.add_model_usage(billed_tokens=100, normalized_usd=.1)
            ledger.finish_model('opaque', accounted=True)
            with self.assertRaises(BudgetExceeded) as stop:
                ledger.admit_model('next')
            self.assertEqual(stop.exception.code, 'model_token_budget_exhausted')

    def test_guard_preserves_codex_reasoning_history_through_http(self):
        async def run():
            async with harness(token_cap=1_000_000) as (client, runtime, calls):
                body = request_body('openrouter', 'responses')
                body['input'] = [{'type':'message', 'role':'user', 'content':body['input']},
                                 {'type':'reasoning', 'id':'r', 'summary':[], 'encrypted_content':'opaque'}]
                reply = await client.post(route('openrouter', 'responses'), json=body)
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(calls[0][1]['input'], body['input'])
        asyncio.run(run())

    def test_concurrent_requests_share_slots_and_accounting(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'MAX_MODEL_REQUESTS':'100', 'MAX_MODEL_TOKENS':'100', 'MAX_MODEL_USD':'1', 'DUNGENESS_MAX_PARALLEL_REQUESTS':'2'}):
            ledger = UsageLedger('test', Path(tmp))
            def admit(i):
                try:
                    ledger.admit_model(str(i))
                    return str(i)
                except BudgetExceeded:
                    return None
            with ThreadPoolExecutor(max_workers=8) as pool:
                admitted = [x for x in pool.map(admit, range(8)) if x is not None]
            self.assertEqual(len(admitted), 4)
            ledger.add_model_usage(billed_tokens=10, normalized_usd=.1)
            ledger.finish_model(admitted[0], accounted=True)
            ledger.admit_model('next')
            ledger.finish_model('next', accounted=False)
            with self.assertRaises(BudgetExceeded) as stop:
                ledger.admit_model('unknown-usage')
            self.assertEqual(stop.exception.code, 'model_accounting_incomplete')

    def test_guard_injects_output_limit_and_rejects_before_network(self):
        async def run():
            async with harness(token_cap=1_000_000) as (client, runtime, calls):
                body = request_body('openrouter', 'responses')
                body['max_output_tokens'] = 65537
                reply = await client.post(route('openrouter', 'responses'), json=body)
                self.assertEqual(reply.status_code, 400)
                self.assertFalse(calls)
                del body['max_output_tokens']
                reply = await client.post(route('openrouter', 'responses'), json=body)
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(calls[0][1]['max_output_tokens'], 16384)
        asyncio.run(run())

    def test_only_reachable_context_rates_are_reserved(self):
        rates = {**RATES, 'long_context': {**RATES, 'threshold_input_tokens': 2000,
                 'input_per_mtok': 20, 'output_per_mtok': 100}}
        short = {'model': 'example', 'input': 'hello'}
        self.assertEqual(bounded_request(short, 'responses', rates),
                         bounded_request(short, 'responses', RATES))
        long = {**short, 'input': 'x'*2000}
        self.assertGreater(bounded_request(long, 'responses', rates)[2],
                           bounded_request(long, 'responses', RATES)[2])

    def test_omitted_output_limit_fits_remaining_budget_but_explicit_is_preserved(self):
        payload = {'model': 'example', 'input': 'hello'}
        body, tokens, usd = bounded_request(payload, 'responses', RATES, available_usd=.05)
        self.assertLess(body['max_output_tokens'], 16384)
        self.assertGreater(body['max_output_tokens'], 1)
        self.assertLessEqual(usd, .05)
        explicit = {**payload, 'max_output_tokens': 16384}
        body, _, usd = bounded_request(explicit, 'responses', RATES, available_usd=.05)
        self.assertEqual(body['max_output_tokens'], 16384)
        self.assertGreater(usd, .05)

    def test_small_budget_does_not_shrink_or_reject_explicit_output_limits(self):
        async def run():
            async with harness(token_cap=1_000_000) as (client, runtime, calls):
                runtime.ledger.usd_limit = .05
                body = request_body('openrouter', 'responses')
                reply = await client.post(route('openrouter', 'responses'), json=body)
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(calls[0][1]['max_output_tokens'], 16384)
                body['max_output_tokens'] = 65536
                reply = await client.post(route('openrouter', 'responses'), json=body)
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(calls[1][1]['max_output_tokens'], 65536)
        asyncio.run(run())

    def test_token_capped_run_ignores_launcher_output_limit(self):
        async def run():
            for ceiling in ('1', '131072'):
                with self.subTest(ceiling=ceiling), patch.dict(os.environ, {'DUNGENESS_MAX_OUTPUT_TOKENS': ceiling}):
                    async with harness(token_cap=1_000_000) as (client, _, calls):
                        url = route('openrouter', 'responses')
                        body = request_body('openrouter', 'responses')
                        reply = await client.post(url, json={**body, 'max_output_tokens': 65_536})
                        self.assertEqual(reply.status_code, 200, reply.text)
                        self.assertEqual(calls[0][1]['max_output_tokens'], 65_536)
                        reply = await client.post(url, json={**body, 'max_output_tokens': 65_537})
                        self.assertEqual(reply.status_code, 400, reply.text)
                        self.assertIn('65536', reply.text)
                        self.assertEqual(len(calls), 1)
        asyncio.run(run())
