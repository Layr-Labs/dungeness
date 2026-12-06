"""A token-count probe must not poison shared inference accounting."""
import unittest
from unittest.mock import patch

import httpx

from test_request_policy import harness, request_body, route


class TokenCountRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_probe_leaves_generation_available_in_both_budget_modes(self):
        for bounded in ('0', '1'):
            for provider in ('anthropic', 'claude-subscription', 'amazon-bedrock-claude'):
                with self.subTest(bounded=bounded, provider=provider), patch.dict(
                        'os.environ', {'DUNGENESS_BOUNDED_REQUESTS':bounded}):
                    async with harness() as (client, runtime, _):
                        calls = []
                        async def upstream(request):
                            calls.append(request)
                            if request.url.path.endswith('count_tokens'):
                                return httpx.Response(200, json={'input_tokens':7})
                            return httpx.Response(200, json={'id':'gen-synthetic', 'type':'message',
                                'content':[], 'usage':{'input_tokens':7, 'output_tokens':1, 'cost':.001}})
                        await runtime.client.aclose()
                        runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
                        body = request_body(provider, 'messages/count_tokens')
                        reply = await client.post(route(provider, 'messages/count_tokens'), json=body)
                        self.assertEqual(reply.status_code, 400, reply.text)
                        diagnostic = reply.json()['diagnostic']
                        self.assertEqual(diagnostic['code'], 'model_operation_unsupported')
                        self.assertEqual(diagnostic['run_action'], 'continue')
                        self.assertFalse(diagnostic['retryable'])
                        self.assertFalse(diagnostic['upstream_request_sent'])
                        self.assertEqual(calls, [])
                        self.assertFalse(runtime.ledger.model_accounting_incomplete)
                        self.assertFalse(runtime.ledger.model_inflight)
                        self.assertEqual(runtime.ledger.counts['model_requests'], 0)
                        self.assertEqual(runtime.ledger.budget_usd_spent, 0)
                        reply = await client.post(route(provider, 'messages'), json=body)
                        self.assertEqual(reply.status_code, 200, reply.text)
                        self.assertEqual(len(calls), 1)
                        self.assertFalse(runtime.ledger.model_accounting_incomplete)
                        self.assertGreater(runtime.ledger.budget_usd_spent, 0)
