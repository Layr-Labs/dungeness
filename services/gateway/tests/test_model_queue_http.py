"""Real sockets exercise disconnects through Uvicorn and all gateway middleware."""
import asyncio
from contextlib import asynccontextmanager
import json
import socket
import unittest

import httpx
import uvicorn

from test_request_policy import harness, request_body, route
import gateway


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


@asynccontextmanager
async def listening():
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(gateway.app, lifespan='off',
        log_level='critical', access_log=False, ws='none'))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        await until(lambda: server.started or task.done())
        if task.done():
            await task
            raise AssertionError('HTTP server exited before starting')
        yield port
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 5)
        finally:
            listener.close()


class ModelQueueHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_waiter_never_reaches_provider_and_live_waiter_continues(self):
        async with harness() as (_, runtime, __):
            runtime.ledger.max_parallel_requests = 1
            runtime.model_queue_timeout_seconds = 3
            entered = []
            release = asyncio.Event()

            async def upstream(request):
                name = json.loads(request.content)['input']
                entered.append(name)
                if name == 'active':
                    await release.wait()
                return httpx.Response(200, json={'id':'gen-synthetic', 'output':[], 'usage':{
                    'input_tokens':2, 'output_tokens':1, 'total_tokens':3, 'cost':.1}})

            await runtime.client.aclose()
            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            path = route('openrouter', 'responses')
            body = request_body('openrouter', 'responses')
            async with listening() as port, httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}') as client:
                first = asyncio.create_task(client.post(path, json={**body, 'input':'active'}))
                alive = None
                writer = None
                try:
                    await until(lambda: entered == ['active'])
                    _, writer = await asyncio.open_connection('127.0.0.1', port)
                    encoded = json.dumps({**body, 'input':'abandoned'}).encode()
                    writer.write((f'POST {path} HTTP/1.1\r\nHost: localhost\r\n'
                        f'Content-Type: application/json\r\nContent-Length: {len(encoded)}\r\n\r\n').encode() + encoded)
                    await writer.drain()
                    await until(lambda: len(runtime.model_waiters) == 1)
                    alive = asyncio.create_task(client.post(path, json={**body, 'input':'live'}))
                    await until(lambda: len(runtime.model_waiters) == 2)
                    writer.close()
                    await writer.wait_closed()
                    # Leave the slot occupied long enough for the server to observe FIN.
                    await asyncio.sleep(.25)
                    release.set()
                    self.assertEqual((await first).status_code, 200)
                    self.assertEqual((await alive).status_code, 200)
                    await until(lambda: not runtime.model_waiters and not runtime.ledger.model_inflight)
                    self.assertEqual(entered, ['active', 'live'])
                    self.assertEqual(runtime.ledger.counts['model_requests'], 2)
                    self.assertAlmostEqual(runtime.ledger.billed_usd_spent, .2)
                    self.assertAlmostEqual(runtime.ledger.budget_usd_spent, .2)
                finally:
                    release.set()
                    if writer is not None:
                        writer.close()
                        await writer.wait_closed()
                    await asyncio.gather(first, *([alive] if alive else []), return_exceptions=True)

    async def test_disconnect_after_dispatch_still_drains_and_accounts_stream(self):
        async with harness() as (_, runtime, __):
            release = asyncio.Event()
            calls = []

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
                    await release.wait()
                    yield b'data: {"type":"response.completed","response":{"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3,"cost":0.1}}}\n\n'
                    yield b'data: [DONE]\n\n'

            async def upstream(request):
                calls.append(request)
                return httpx.Response(200, stream=Stream(), headers={'content-type':'text/event-stream'})

            await runtime.client.aclose()
            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            async with listening() as port:
                reader, writer = await asyncio.open_connection('127.0.0.1', port)
                try:
                    encoded = json.dumps({**request_body('openrouter', 'responses'), 'stream':True}).encode()
                    path = route('openrouter', 'responses')
                    writer.write((f'POST {path} HTTP/1.1\r\nHost: localhost\r\n'
                        f'Content-Type: application/json\r\nContent-Length: {len(encoded)}\r\n\r\n').encode() + encoded)
                    await writer.drain()
                    await asyncio.wait_for(reader.readuntil(b'hello'), 5)
                    writer.close()
                    await writer.wait_closed()
                    release.set()
                    await until(lambda: not runtime.ledger.model_inflight)
                    self.assertEqual(len(calls), 1)
                    self.assertFalse(runtime.ledger.model_accounting_incomplete)
                    self.assertEqual(runtime.ledger.counts['model_tokens'], 3)
                    self.assertAlmostEqual(runtime.ledger.billed_usd_spent, .1)
                    self.assertAlmostEqual(runtime.ledger.budget_usd_spent, .1)
                finally:
                    release.set()
                    writer.close()
                    await writer.wait_closed()
