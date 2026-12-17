"""Unit tests for the local OpenAI OAuth gateway route and package isolation."""
from __future__ import annotations

import asyncio
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
for entry in (str(REPO / "src"), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from dungeness.package.runner import (
    build_gateway_environment,
    load_verified_tools,
    validate_package_spec,
)
from test_package_runner import HEX_ZERO, _base_spec, _make_fake_tools


class OpenAIOAuthGatewayTests(unittest.TestCase):
    def test_openai_oauth_rejects_legacy_compiler(self) -> None:
        from dungeness.compiler import build_compose

        with self.assertRaisesRegex(ValueError, "requires the local package runner"):
            build_compose("oauth", {}, {}, provider="openai-oauth")

    def test_offline_package_validation_ignores_invalid_gateway_access_selection(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        spec = _base_spec(source=root / "p", source_sha=HEX_ZERO, tools=root / "t",
                          tools_sha=HEX_ZERO, harness_dir=root / "h", output=root / "o")
        with patch.dict(os.environ, {"DUNGENESS_ACCESS_SELECTION": "invalid"}):
            validated = validate_package_spec(spec)
        self.assertEqual(validated["model_access"]["mode"], "offline")

    def test_openai_oauth_launch_uses_run_scoped_bridge_and_key(self) -> None:
        from dungeness.package.runner import _run_harness_phase

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tools = root / "tools"
        tools_sha = _make_fake_tools(tools)
        author, checks, _ = load_verified_tools(tools, tools_sha)
        output = root / "out"
        output.mkdir()
        engine = checks.DockerChecks(author, {}, output)
        credentials = root / "credentials.json"
        upstream_token = "synthetic-upstream-bearer"
        credentials.write_text(json.dumps({
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN": upstream_token,
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT": "2099-01-01T00:00:00Z",
        }))
        credentials.chmod(0o600)
        spec = _base_spec(source=root / "p", source_sha=HEX_ZERO, tools=tools, tools_sha=tools_sha,
                          harness_dir=root / "h", output=output)
        spec["harness"].update(source_dir=None, entrypoint=["true"])
        spec["limits"]["max_model_credits"] = 2.0
        spec["model_access"] = {
            "mode": "live", "primary_model": {"provider": "openai-oauth", "name": "gpt-6.2-sol"},
            "allowed_models": [["openai-oauth", "gpt-6.2-sol"]], "credentials_file": str(credentials),
        }
        spec = validate_package_spec(spec)

        def fake_docker(*args):
            if args[0] == "inspect":
                return json.dumps({"Running": False, "Error": "", "ExitCode": 0})
            return ""

        docker = self.enterContext(patch.object(author, "docker", side_effect=fake_docker))
        self.enterContext(patch("dungeness.package.runner.wait_container_healthy"))
        self.enterContext(patch("dungeness.package.runner._wait_gateway_settled", return_value={}))
        _run_harness_phase(author=author, checks=checks, engine=engine, spec=spec, source=root / "p",
                           definition={"id": "fixture", "release": "1", "evaluator": {"candidate_path": "sol.txt"}},
                           env={"limits": {"harness": {}}}, stage=root / "stage", output=output)
        args = [call.args for call in docker.call_args_list]
        agent_net, egress_net = [a[-1] for a in args if a[:2] == ("network", "create")]
        self.assertIn(("network", "create", "--internal", agent_net), args)
        self.assertIn(("network", "create", "--driver", "bridge", egress_net), args)
        self.assertNotEqual(egress_net, "bridge")
        gateway = next(a for a in args if a[0] == "create")
        self.assertEqual(gateway[gateway.index("--network") + 1], egress_net)
        gateway_name = gateway[gateway.index("--name") + 1]
        self.assertIn(("network", "connect", "--alias", "gateway", agent_net, gateway_name), args)
        self.assertIn(("network", "rm", agent_net), args)
        self.assertIn(("network", "rm", egress_net), args)
        self.assertNotIn(upstream_token, repr(args))
        harness = engine.created[0]
        self.assertEqual(harness["network"], agent_net)
        key = harness["env"]["OPENAI_API_KEY"]
        self.assertNotEqual(key, "testbed")
        self.assertIn(f"DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY={key}", gateway)
        self.assertNotIn(upstream_token, repr(harness))
        self.assertNotIn("DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY", harness["env"])
        for artifact in (*(root / "stage").rglob("*"), *output.rglob("*")):
            if artifact.is_file():
                body = artifact.read_bytes()
                self.assertNotIn(upstream_token.encode(), body, str(artifact))
                self.assertNotIn(key.encode(), body, str(artifact))

    def test_openai_oauth_gateway_through_package_spec(self) -> None:
        import httpx
        from dungeness.credential_access import credential_requirements, prepare_credentials
        from dungeness.package.runner import _collect_supplied_credentials, gateway_model_url

        self.enterContext(patch.object(sys, "path", [
            str(REPO / "services/gateway/tests"), str(REPO / "services/gateway"), *sys.path,
        ]))
        import test_gateway
        import gateway
        from gateway_runtime import Gateway

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        token = "synthetic-openai-oauth-canary"
        gateway_key = "synthetic-oauth-run-gateway-key-01"
        credentials = root / "credential-input.json"
        deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        supplied = {
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN": token,
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT": deadline.isoformat(),
            "TESTBED_UNRELATED_ACCESS_TOKEN": "not-used",
        }
        credentials.write_text(json.dumps(supplied))
        credentials.chmod(0o600)
        provider, model = "openai-oauth", "gpt-6.2-sol"
        spec = _base_spec(source=root / "p", source_sha=HEX_ZERO, tools=root / "t",
                          tools_sha=HEX_ZERO, harness_dir=root / "h", output=root / "o")
        spec["limits"].update(max_model_credits=2.0, max_model_tokens=100)
        oauth_access = {
            "mode": "live", "primary_model": {"provider": provider, "name": model},
            "allowed_models": [[provider, model]], "max_parallel_requests": 1,
            "credentials_file": str(credentials),
        }
        spec["model_access"] = oauth_access
        for updates in ({"max_parallel_requests": 2}, {"model_https_proxy": "http://proxy.invalid"},
                        {"allowed_models": [[provider, model], ["openai", model]]}):
            with self.subTest(updates=updates), self.assertRaisesRegex(ValueError, "Local package access route"):
                validate_package_spec({**spec, "model_access": {**oauth_access, **updates}})

        spec = validate_package_spec(spec)
        ma = spec["model_access"]
        base = gateway_model_url(ma)
        self.assertEqual(base, "http://gateway:8080/model/openai-oauth/v1")
        usage = root / "usage"
        usage.mkdir(mode=0o700)
        env = build_gateway_environment(spec, env={})
        self.assertEqual(env["DUNGENESS_MAX_PARALLEL_REQUESTS"], "1")
        self.assertEqual(env["DUNGENESS_BOUNDED_REQUESTS"], "0")
        self.assertNotIn(token, json.dumps(env))
        with self.assertRaisesRegex(ValueError, "Invalid local OpenAI OAuth gateway configuration"):
            with patch.dict(os.environ, {**env, "TESTBED_USAGE_DIR": str(usage)}, clear=True):
                Gateway()
        for bad_key in ("   ", '"', "short-key"):
            with self.subTest(bad_key=bad_key), self.assertRaisesRegex(ValueError, "missing or invalid run gateway key"):
                with patch.dict(os.environ, {**env, "TESTBED_USAGE_DIR": str(usage),
                                             "DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY": bad_key}, clear=True):
                    Gateway()
        with self.assertRaisesRegex(ValueError, "DUNGENESS_LOCAL_OPENAI_OAUTH=1 is required"):
            without_flag = {k: v for k, v in env.items() if k != "DUNGENESS_LOCAL_OPENAI_OAUTH"}
            with patch.dict(os.environ, {**without_flag, "TESTBED_USAGE_DIR": str(usage)}, clear=True):
                Gateway()
        with self.assertRaisesRegex(ValueError, "fixed upstream"):
            with patch.dict(os.environ, {**env, "OPENAI_OAUTH_UPSTREAM_BASE_URL": "https://other.invalid/v1"}, clear=True):
                Gateway()

        payload = {
            "model": model, "stream": True, "store": False, "instructions": "Be brief.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}],
        }
        forwarded = []

        def upstream_transport(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
            self.assertEqual(request.headers["authorization"], "Bearer " + token)
            self.assertEqual(request.headers["accept"], "text/event-stream")
            self.assertNotIn("chatgpt-account-id", request.headers)
            forwarded.append(json.loads(request.read()))
            completed = {"type": "response.completed", "response": {
                "output": [{"type": "message", "content": [{"type": "output_text", "text": token + " " + gateway_key}]}],
                "usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
            }}
            sse = f"event: response.completed\ndata: {json.dumps(completed)}\n\n".encode()
            midpoint = sse.index(token.encode()) + len(token) // 2

            class ChunkedStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield sse[:midpoint]
                    yield sse[midpoint:]

            return httpx.Response(200, stream=ChunkedStream(), headers={"content-type": "text/event-stream"})

        async def check_http():
            runtime = Gateway()
            await runtime.client.aclose()
            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_transport))
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app)) as client:
                        url = base + "/responses"
                        for headers in ({}, {"authorization": "Bearer wrong-run-key"}, {"x-request-id": gateway_key}):
                            with self.subTest(headers=headers):
                                denied = await client.post(url, json=payload, headers=headers)
                                self.assertEqual(denied.status_code, 401, "VERIFY: OpenAI OAuth gateway admitted an unauthorized request")
                                self.assertEqual(denied.json()["diagnostic"]["code"], "gateway_authentication_required")
                                self.assertEqual(denied.headers["www-authenticate"], "Bearer")
                                self.assertNotIn(gateway_key, denied.headers.get("x-request-id", ""))
                                self.assertNotIn(gateway_key, denied.text)
                        client.headers["authorization"] = "Bearer " + gateway_key
                        for updates in (
                            {"store": True}, {"stream": False},
                            {"max_output_tokens": 10}, {"previous_response_id": None},
                            {"metadata": {}}, {"temperature": 0}, {"tools": []},
                            {"reasoning": {"max_tokens": 10}},
                            {"reasoning": {"effort": []}},
                            {"reasoning": {"effort": "none"}},
                            {"reasoning": {"summary": 123}},
                            {"text": {"verbosity": []}},
                            {"text": {"format": None}},
                            {"text": {"format": {"type": "json_schema"}}},
                            {"text": {"format": {"type": "json_schema", "name": "out"}}},
                            {"text": {"format": {"type": "json_schema", "json_schema": {"name": "out", "schema": {"type": "object"}}}}},
                            {"text": {"format": {"type": "json_schema", "name": "bad name", "schema": {"type": "object"}}}},
                            {"text": {"format": {"type": "json_schema", "name": "out", "schema": {"type": "array", "items": {"type": "string"}}}}},
                            {"text": {"format": {"type": "json_schema", "name": "out", "schema": {"type": "object"}, "strict": "true"}}},
                            {"text": {"format": {"type": "json_schema", "name": "out", "schema": {"type": "object"}, "strict": None}}},
                            {"input": "implicit context"},
                            {"input": [{"role": "system", "content": "system message"}]},
                            {"input": [{"role": "user", "content": "hi", "extra": 1}]},
                            {"input": [{"role": "assistant", "content": [{"type": "input_text", "text": "wrong"}]}]},
                            {"input": [{"role": "user", "content": [{"type": "output_text", "text": "wrong"}]}]},
                            {"input": [{"role": "user", "content": [{"type": "input_text", "text": "hi", "extra": 1}]}]},
                            {"input": [{"role": "user", "content": [{"type": "input_image"}]}]},
                            {"model": "gpt-6.2-astra"},
                        ):
                            with self.subTest(payload=updates):
                                rejected = await client.post(url, json={**payload, **updates})
                                self.assertEqual(rejected.status_code, 400, "VERIFY: incompatible OpenAI OAuth request reached upstream")
                        base_schema = {**payload, "text": {"format": {"type": "json_schema", "name": "out", "schema": {"type": "object", "minimum": 1}}}}
                        nan_body = json.dumps(base_schema).replace(": 1", ": NaN")
                        dup_nan_body = json.dumps(base_schema).replace('"minimum": 1', '"minimum": NaN, "minimum": 1')
                        inf_body = json.dumps(base_schema).replace(": 1", ": 1e999")
                        surrogate_body = json.dumps({**payload, "instructions": "SURROGATE"}).replace('"SURROGATE"', '"\\ud800"')
                        dup_surrogate_body = json.dumps({**payload, "instructions": "OK"}).replace('"instructions": "OK"', '"instructions": "\\ud800", "instructions": "OK"')
                        dup_store_body = json.dumps(payload).replace('"store": false', '"store": true, "store": false')
                        for raw_bad in (nan_body, dup_nan_body, inf_body, surrogate_body, dup_surrogate_body, dup_store_body):
                            rejected_nan = await client.post(url, content=raw_bad, headers={"content-type": "application/json"})
                            self.assertEqual(rejected_nan.status_code, 400, "VERIFY: incompatible OpenAI OAuth request reached upstream")
                        with patch.object(runtime, "local_openai_oauth", False):
                            denied = await client.post(url, json=payload)
                            self.assertEqual(denied.status_code, 400)
                            self.assertEqual(denied.json()["diagnostic"]["code"], "local_package_required")
                        expired = {**supplied, "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT":
                                   (deadline - timedelta(hours=1)).isoformat()}
                        with prepare_credentials(credential_requirements([provider]), expired) as (paths, _):
                            with patch.dict(os.environ, paths):
                                denied = await client.post(url, json=payload)
                                self.assertEqual(denied.json()["diagnostic"]["code"], "provider_credentials_unavailable")
                        self.assertEqual(forwarded, [])

                        accepted, stopped = await asyncio.gather(
                            client.post(url, json=payload),
                            client.post(url, json=payload),
                        )
                        if accepted.status_code != 200:
                            accepted, stopped = stopped, accepted
                        self.assertEqual(accepted.status_code, 200, accepted.text)
                        self.assertIn("response.completed", accepted.text)
                        self.assertNotIn(token, accepted.text)
                        self.assertNotIn(gateway_key, accepted.text)
                        self.assertEqual(stopped.status_code, 429, stopped.text)
                        self.assertEqual(stopped.json()["code"], "request_budget_exhausted")
                        self.assertIn("used its 1 allowed model request", stopped.json()["error"])
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

        required = credential_requirements([provider])
        with self.assertRaisesRegex(ValueError, "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN is missing"):
            with prepare_credentials(required, {"TESTBED_OPENAI_API_KEY": "fallback-not-used"}):
                self.fail("Untargeted credentials must not satisfy the OpenAI OAuth route.")
        logs = StringIO()
        with prepare_credentials(required, _collect_supplied_credentials(ma)) as (paths, _):
            staged = Path(paths["DUNGENESS_CREDENTIALS_FILE"])
            self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(json.loads(staged.read_text())),
                             {"OPENAI_OAUTH_ACCESS_TOKEN", "OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT"})
            with patch.dict(os.environ, {**env, **paths, "TESTBED_USAGE_DIR": str(usage),
                                         "DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY": gateway_key}, clear=True):
                with redirect_stderr(logs):
                    asyncio.run(check_http())
        self.assertEqual(forwarded, [payload])
        self.assertFalse(staged.exists())
        self.assertNotIn(token, logs.getvalue())
        self.assertNotIn(gateway_key, logs.getvalue())
        events = test_gateway.canonical_events(usage, "model.accounting")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["total_tokens"], 10)
        self.assertGreater(events[0]["normalized_usd"], 0)
        self.assertIsNone(events[0]["billed_usd"])
        for artifact in usage.iterdir():
            self.assertNotIn(token.encode(), artifact.read_bytes(), artifact.name)
            self.assertNotIn(gateway_key.encode(), artifact.read_bytes(), artifact.name)

    def test_numeric_run_key_in_schema_redacts_without_breaking_forwarding(self) -> None:
        import httpx
        from dungeness.credential_access import credential_requirements, prepare_credentials
        from dungeness.package.runner import gateway_model_url

        self.enterContext(patch.object(sys, "path", [
            str(REPO / "services/gateway/tests"), str(REPO / "services/gateway"), *sys.path,
        ]))
        import test_gateway
        import gateway
        from gateway_runtime import Gateway

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        usage = root / "usage"
        usage.mkdir()
        token = "synthetic-openai-oauth-canary"
        numeric_key = "1" * 32
        deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
        provider, model = "openai-oauth", "gpt-6.2-sol"
        forwarded = []
        payload = {
            "model": model, "stream": True, "store": False, "instructions": "Answer concisely.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}],
            "text": {"format": {
                "type": "json_schema", "name": "answer", "strict": True,
                "schema": {"type": "object", "properties": {"v": {"type": "string", "maxLength": int(numeric_key)}}},
            }},
        }

        async def upstream(request: httpx.Request) -> httpx.Response:
            forwarded.append(json.loads(request.content))
            sse = (
                "event: response.completed\n"
                f"data: {json.dumps({'type': 'response.completed', 'response': {'usage': {'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5}}})}\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

        async def run() -> None:
            runtime = Gateway()
            await runtime.client.aclose()
            runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            try:
                with patch.object(gateway, "gateway", runtime):
                    transport = httpx.ASGITransport(app=gateway.app)
                    async with httpx.AsyncClient(
                        transport=transport,
                        headers={"authorization": f"Bearer {numeric_key}"},
                    ) as client:
                        response = await client.post(gateway_model_url(validated["model_access"]) + "/responses", json=payload)
                        self.assertEqual(response.status_code, 200, response.text)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

        supplied = {
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN": token,
            "TESTBED_OPENAI_OAUTH_ACCESS_TOKEN_EXPIRES_AT": deadline.isoformat(),
        }
        credentials = root / "credentials.json"
        credentials.write_text(json.dumps(supplied))
        credentials.chmod(0o600)
        spec = _base_spec(source=root / "p", source_sha=HEX_ZERO, tools=root / "t",
                          tools_sha=HEX_ZERO, harness_dir=root / "h", output=root / "o")
        spec["limits"].update(max_model_credits=2.0, max_model_tokens=100)
        spec["model_access"] = {
            "mode": "live", "primary_model": {"provider": provider, "name": model},
            "allowed_models": [[provider, model]], "max_parallel_requests": 1,
            "credentials_file": str(credentials),
        }
        validated = validate_package_spec(spec)
        env = build_gateway_environment(validated, env={})
        with prepare_credentials(credential_requirements([provider]), supplied) as (paths, _):
            with patch.dict(os.environ, {
                **env, **paths, "TESTBED_USAGE_DIR": str(usage),
                "DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY": numeric_key,
                "TESTBED_CAPTURE_PROMPTS": "1",
            }, clear=True):
                asyncio.run(run())
        self.assertEqual(forwarded, [payload])
        events = test_gateway.canonical_events(usage, "model.request")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["request"]["text"]["format"]["schema"]["properties"]["v"]["maxLength"], "[REDACTED]")
        captured = list((usage / "prompts").glob("*.json"))
        self.assertEqual(len(captured), 1)
        self.assertEqual(json.loads(captured[0].read_text())["text"]["format"]["schema"]["properties"]["v"]["maxLength"], "[REDACTED]")
        for artifact in usage.rglob("*"):
            if artifact.is_file():
                self.assertNotIn(numeric_key.encode(), artifact.read_bytes(), str(artifact))

    def test_offline_validator_preserves_unbounded_openai_oauth_request(self) -> None:
        import subprocess

        self.enterContext(patch.object(sys, "path", [str(REPO / "services/gateway"), *sys.path]))
        from gateway_request_policy import validate_model_request
        from gateway_reservations import validate_generation

        payload = {
            "model": "gpt-6.2-sol", "stream": True, "store": False,
            "instructions": "Answer concisely.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hello"}]}],
        }
        checked, tokens, usd = validate_generation(
            "openai-oauth", "responses", payload,
            {"input_per_mtok": 1.0, "cached_read_per_mtok": 0.1, "output_per_mtok": 2.0},
        )
        self.assertEqual(checked, payload)
        self.assertIsNone(tokens)
        self.assertIsNone(usd)
        validate_model_request("openai-oauth", "responses", checked)

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        request_file = root / "request.json"
        request_file.write_text(json.dumps(payload))
        result = subprocess.run(
            [sys.executable, str(REPO / "tools/validate-model-request.py"),
             "--provider", "openai-oauth", "--operation", "responses", "--request", str(request_file)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        output = json.loads(result.stdout)
        self.assertTrue(output["valid"])
        self.assertIsNone(output["reservation_tokens"])
        self.assertIsNone(output["reservation_usd"])


if __name__ == "__main__":
    unittest.main()
