"""Gateway-mediated stateless evaluator tests: isolation, concurrency, budgets, retention."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
import test_gateway  # noqa: F401 - sets default offline gateway environment
import gateway
from gateway_runtime import Gateway
from gateway_usage import UsageLedger


def candidate_digest(files: dict[str, str]) -> str:
    checksum = hashlib.sha256()
    for name, text in sorted(files.items()):
        checksum.update(name.encode("utf-8") + b"\0" + text.encode("utf-8") + b"\0")
    return checksum.hexdigest()


class EvaluatorSettingsTests(unittest.TestCase):
    def test_invalid_evaluator_settings_fail_before_opening_resources(self) -> None:
        bad_envs = [
            {"DUNGENESS_EVALUATOR_PORT": "http://attacker.invalid:8090"},
            {"DUNGENESS_EVALUATOR_PORT": "0"},
            {"DUNGENESS_EVALUATOR_PORT": "70000"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_MAX_SUBMISSIONS": "-1"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "0"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "17"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_EVALUATOR_MAX_WAITERS": "-1"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_EVALUATOR_MAX_WAITERS": "33"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_EVALUATOR_DIRECTION": "sideways"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_EVALUATOR_TIMEOUT_SECONDS": "nan"},
            {"DUNGENESS_EVALUATOR_PORT": "8090", "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": "0"},
        ]
        for overrides in bad_envs:
            with self.subTest(overrides=overrides), patch.dict(os.environ, overrides), \
                    patch("gateway_runtime.UsageLedger") as ledger, \
                    patch("gateway_runtime.httpx.AsyncClient") as client:
                with self.assertRaises(ValueError):
                    Gateway()
                ledger.assert_not_called()
                client.assert_not_called()

    def test_compiler_requires_stateless_sidecar_contract_and_healthcheck(self) -> None:
        from dungeness import compiler
        import yaml

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy_serve = root / "legacy_serve.py"
            legacy_serve.write_text("USAGE_DIR = '/var/lib/testbed/usage'\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "stateless-evaluator-v1"):
                compiler.require_stateless_sidecar_contract(legacy_serve)

            stateless_serve = root / "serve.py"
            stateless_serve.write_text(
                'SIDECAR_CONTRACT = "stateless-evaluator-v1"\n', encoding="utf-8"
            )
            compiler.require_stateless_sidecar_contract(stateless_serve)

            compose = yaml.safe_load(
                compiler.build_compose(
                    "contract-check-run",
                    {"historical_cutoff": {}},
                    {
                        "web": {"searches": 0, "fetches": 0},
                        "model": {"requests": 5, "total_tokens": 1000},
                    },
                    dev_scorer={"port": 8090, "context": "eval-sidecar", "submissions": 5},
                    provider="openai",
                    max_usd=1,
                    command_policy={
                        "models": [
                            {
                                "provider": "openai",
                                "request_model": "gpt-6-astra",
                                "base_url": "http://gateway:8080/model/openai/v1",
                            }
                        ]
                    },
                )
            )
            health_cmd = " ".join(compose["services"]["dev-scorer"]["healthcheck"]["test"])
            self.assertIn("stateless-evaluator-v1", health_cmd)
            self.assertNotIn("volumes", compose["services"]["dev-scorer"])


class EvaluatorMediationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_evaluator_returns_404(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"TESTBED_USAGE_DIR": folder, "DUNGENESS_EVALUATOR_PORT": ""}
        ):
            runtime = Gateway()
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        self.assertEqual((await client.get("/evaluator/status")).status_code, 404)
                        self.assertEqual(
                            (await client.post("/evaluator/score", content=b"abc")).status_code,
                            404,
                        )
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_opaque_forwarding_strips_credentials_retains_snapshots_and_orders_events(
        self,
    ) -> None:
        files = {
            "mod.rs": "mod arithmetic;\npub fn point_add() {}\n",
            "arithmetic.rs": "pub mod mul;\n",
            "arithmetic/mul.rs": "pub const K: u32 = 7;\n",
        }
        c_digest = candidate_digest(files)
        seen_requests: list[httpx.Request] = []

        def scorer_transport(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            self.assertEqual(str(request.url), "http://dev-scorer:8090/score")
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn("cookie", request.headers)
            body = request.read()
            if body == b"malformed-tar":
                return httpx.Response(400, json={"error": "invalid candidate archive"})
            if body == b"compile-fail":
                return httpx.Response(
                    200,
                    json={
                        "status": "compile_error",
                        "score": 1e18,
                        "avg_toffoli": None,
                        "peak_qubits": None,
                        "candidate_sha256": "b" * 64,
                        "detail": "stderr:\ncannot find value `x`",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "score": 1200,
                    "avg_toffoli": 120,
                    "peak_qubits": 10,
                    "note": "real objective",
                    "candidate_sha256": c_digest,
                    "retained_candidate": {
                        "schema_version": 1,
                        "candidate_sha256": c_digest,
                        "files": files,
                    },
                },
            )

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "mediated-eval-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "2",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "1",
                "DUNGENESS_EVALUATOR_DIRECTION": "minimize",
                "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": "1024",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(scorer_transport),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        initial = await client.get("/evaluator/status")
                        self.assertEqual(
                            initial.json(),
                            {
                                "submissions_used": 0,
                                "submissions_limit": 2,
                                "submissions_remaining": 2,
                                "best_score": None,
                                "max_parallel_evaluations": 1,
                            },
                        )

                        # Transport rejections consume zero submissions and never hit dev-scorer.
                        self.assertEqual(
                            (await client.post("/evaluator/score?x=1", content=b"ok")).status_code,
                            400,
                        )
                        self.assertEqual(
                            (await client.post("/evaluator/score", content=b"")).status_code,
                            400,
                        )
                        self.assertEqual(
                            (
                                await client.post(
                                    "/evaluator/score", content=b"x" * 1025
                                )
                            ).status_code,
                            400,
                        )
                        self.assertEqual(
                            (
                                await client.post(
                                    "/evaluator/score",
                                    content=b"ok",
                                    headers={"content-type": "application/json"},
                                )
                            ).status_code,
                            400,
                        )
                        self.assertEqual(len(seen_requests), 0)

                        # Malformed archive (400 from dev-scorer) refunds the submission.
                        bad = await client.post(
                            "/evaluator/score",
                            content=b"malformed-tar",
                            headers={
                                "content-type": "application/x-tar",
                                "authorization": "Bearer secret-must-not-leak",
                            },
                        )
                        self.assertEqual(bad.status_code, 400)
                        self.assertEqual(
                            (await client.get("/evaluator/status")).json()["submissions_used"],
                            0,
                        )

                        # Valid passing evaluation commits event + passing-candidates snapshot.
                        raw_tar = b"tar-bytes-for-valid-candidate"
                        ok = await client.post(
                            "/evaluator/score",
                            content=raw_tar,
                            headers={
                                "content-type": "application/x-tar",
                                "authorization": "Bearer secret-must-not-leak",
                            },
                        )
                        self.assertEqual(ok.status_code, 200, ok.text)
                        ok_json = ok.json()
                        self.assertNotIn("retained_candidate", ok_json)
                        self.assertEqual(ok_json["status"], "ok")
                        self.assertEqual(ok_json["score"], 1200)
                        self.assertEqual(ok_json["evaluation_id"], "evaluation:2")
                        self.assertEqual(ok_json["run_id"], "mediated-eval-run")
                        self.assertEqual(ok_json["submissions_remaining"], 1)
                        self.assertEqual(
                            ok_json["source_sha256"], hashlib.sha256(raw_tar).hexdigest()
                        )
                        self.assertEqual(ok_json["candidate_sha256"], c_digest)

                        retained_file = Path(folder) / "passing-candidates" / f"{c_digest}.json"
                        self.assertTrue(retained_file.is_file())
                        self.assertEqual(retained_file.stat().st_mode & 0o777, 0o600)
                        self.assertEqual(
                            json.loads(retained_file.read_text()),
                            {
                                "schema_version": 1,
                                "candidate_sha256": c_digest,
                                "files": files,
                            },
                        )

                        # Compile error consumes the 2nd submission, keeps best_score=1200, includes detail.
                        failed = await client.post(
                            "/evaluator/score",
                            content=b"compile-fail",
                            headers={"content-type": "application/x-tar"},
                        )
                        self.assertEqual(failed.status_code, 200)
                        self.assertEqual(failed.json()["status"], "compile_error")
                        self.assertIn("cannot find value", failed.json()["detail"])
                        self.assertEqual(failed.json()["submissions_remaining"], 0)

                        # 3rd submission hits budget cap (429) without calling dev-scorer again.
                        before_calls = len(seen_requests)
                        exhausted = await client.post(
                            "/evaluator/score",
                            content=b"extra-attempt",
                            headers={"content-type": "application/x-tar"},
                        )
                        self.assertEqual(exhausted.status_code, 429)
                        self.assertEqual(len(seen_requests), before_calls)

                        status_after = (await client.get("/evaluator/status")).json()
                        self.assertEqual(
                            status_after,
                            {
                                "submissions_used": 2,
                                "submissions_limit": 2,
                                "submissions_remaining": 0,
                                "best_score": 1200,
                                "max_parallel_evaluations": 1,
                            },
                        )

                # Verify canonical gateway event ledger has monotonic integer sequences and usage snapshots.
                events = [
                    json.loads(line)
                    for line in (Path(folder) / "events.jsonl").read_text().splitlines()
                    if line.strip()
                ]
                eval_events = [
                    e
                    for e in events
                    if e.get("source") == "evaluator"
                    and e.get("kind") == "evaluation.completed"
                ]
                self.assertEqual(
                    [e["data"]["status"] for e in eval_events],
                    ["ok", "compile_error", "budget_rejected"],
                )
                self.assertTrue(all(type(e["sequence"]) is int for e in eval_events))
                self.assertEqual(
                    [e["sequence"] for e in eval_events],
                    sorted(e["sequence"] for e in eval_events),
                )
                self.assertIn("usage", eval_events[0])

                # Reloading UsageLedger after a restart preserves counts, best_score and next ID.
                reloaded = UsageLedger("mediated-eval-run", Path(folder))
                self.assertEqual(reloaded.evaluation["submissions_used"], 2)
                self.assertEqual(reloaded.evaluation["submissions_limit"], 2)
                self.assertEqual(reloaded.evaluation["best_score"], 1200)
                self.assertGreaterEqual(reloaded.evaluation_next_id, 2)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_parallel_slots_allow_three_concurrent_and_queue_fourth_out_of_order(
        self,
    ) -> None:
        active = 0
        peak_active = 0
        three_entered = asyncio.Event()
        release_slow = asyncio.Event()

        async def async_scorer(request: httpx.Request) -> httpx.Response:
            nonlocal active, peak_active
            idx = int(request.read().decode())
            active += 1
            peak_active = max(peak_active, active)
            if peak_active >= 3:
                three_entered.set()
            try:
                if idx in (1, 2):
                    await release_slow.wait()
                else:
                    await three_entered.wait()
                files = {"mod.rs": f"pub const N: usize = {idx};\n"}
                digest = candidate_digest(files)
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "score": idx * 10,
                        "candidate_sha256": digest,
                        "retained_candidate": {
                            "schema_version": 1,
                            "candidate_sha256": digest,
                            "files": files,
                        },
                    },
                )
            finally:
                active -= 1

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "parallel-eval-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "10",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "3",
                "DUNGENESS_EVALUATOR_DIRECTION": "maximize",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(async_scorer),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        t1 = asyncio.create_task(client.post("/evaluator/score", content=b"1"))
                        t2 = asyncio.create_task(client.post("/evaluator/score", content=b"2"))
                        t3 = asyncio.create_task(client.post("/evaluator/score", content=b"3"))
                        await asyncio.wait_for(three_entered.wait(), timeout=3)
                        t4 = asyncio.create_task(client.post("/evaluator/score", content=b"4"))
                        # Request 3 finishes out-of-order while 1 and 2 are still running!
                        r3 = await asyncio.wait_for(t3, timeout=3)
                        self.assertEqual(r3.json()["score"], 30)
                        # Slot freed by 3 lets 4 finish while 1 and 2 still block!
                        r4 = await asyncio.wait_for(t4, timeout=3)
                        self.assertEqual(r4.json()["score"], 40)
                        release_slow.set()
                        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=3)
                        self.assertEqual(r1.json()["score"], 10)
                        self.assertEqual(r2.json()["score"], 20)
                        self.assertEqual(peak_active, 3)
                        # Direction is maximize, so best_score must be 40!
                        status = (await client.get("/evaluator/status")).json()
                        self.assertEqual(status["best_score"], 40)
                        self.assertEqual(status["submissions_used"], 4)
                        self.assertEqual(status["max_parallel_evaluations"], 3)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_tampered_retained_candidate_fails_closed_without_writing_snapshot(
        self,
    ) -> None:
        bad_cases = [
            # Legacy scorer omitting retained_candidate on passing status
            {
                "status": "ok",
                "score": 1,
                "candidate_sha256": candidate_digest({"mod.rs": "legacy"}),
            },
            # Passing 'valid' status omitting retained_candidate
            {
                "status": "valid",
                "score": 1,
                "candidate_sha256": candidate_digest({"mod.rs": "legacy"}),
            },
            # Passing 'ok' status with missing/non-finite score
            {
                "status": "ok",
                "score": None,
                "candidate_sha256": candidate_digest({"mod.rs": "no-score"}),
                "retained_candidate": {
                    "schema_version": 1,
                    "candidate_sha256": candidate_digest({"mod.rs": "no-score"}),
                    "files": {"mod.rs": "no-score"},
                },
            },
            # Digest mismatch
            {
                "status": "ok",
                "score": 1,
                "candidate_sha256": "a" * 64,
                "retained_candidate": {
                    "schema_version": 1,
                    "candidate_sha256": "a" * 64,
                    "files": {"mod.rs": "tampered"},
                },
            },
            # Path traversal
            {
                "status": "ok",
                "score": 1,
                "candidate_sha256": candidate_digest({"../escape.rs": "bad"}),
                "retained_candidate": {
                    "schema_version": 1,
                    "candidate_sha256": candidate_digest({"../escape.rs": "bad"}),
                    "files": {"../escape.rs": "bad"},
                },
            },
        ]
        for bad_payload in bad_cases:
            with self.subTest(bad_payload=bad_payload), tempfile.TemporaryDirectory() as folder, patch.dict(
                os.environ,
                {
                    "TESTBED_RUN_ID": "tamper-test",
                    "TESTBED_USAGE_DIR": folder,
                    "DUNGENESS_EVALUATOR_PORT": "8090",
                    "DUNGENESS_MAX_SUBMISSIONS": "5",
                },
            ):
                runtime = Gateway()
                await runtime.evaluator.aclose()
                runtime.evaluator.client = httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _req, p=bad_payload: httpx.Response(200, json=p)
                    ),
                    follow_redirects=False,
                )
                try:
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=gateway.app),
                            base_url="http://gateway",
                        ) as client:
                            resp = await client.post("/evaluator/score", content=b"candidate")
                            self.assertEqual(resp.status_code, 502)
                            self.assertFalse((Path(folder) / "passing-candidates").exists())
                            events = [
                                json.loads(line)
                                for line in (Path(folder) / "events.jsonl").read_text().splitlines()
                                if line.strip()
                            ]
                            eval_statuses = [
                                e["data"]["status"]
                                for e in events
                                if e.get("source") == "evaluator"
                                and e.get("kind") == "evaluation.completed"
                            ]
                            self.assertEqual(eval_statuses, ["error"])
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()

    async def test_ascii_escaped_unicode_snapshot_exceeding_16mib_is_retained(self) -> None:
        # ~6 MiB of 2-byte UTF-8 comment text expands 3x to ~18 MiB when ensure_ascii=True.
        unicode_comment = "// " + ("α" * 1500) + "\n"  # 3004 UTF-8 bytes -> 9006 ASCII-escaped bytes
        large_source = (unicode_comment * 2000) + "pub fn build() {}\n"  # ~6.0 MiB UTF-8
        self.assertLess(len(large_source.encode("utf-8")), 8 * 1024 * 1024)
        files = {"mod.rs": large_source}
        digest = candidate_digest(files)
        escaped_body = json.dumps(
            {
                "status": "ok",
                "score": 99,
                "candidate_sha256": digest,
                "retained_candidate": {
                    "schema_version": 1,
                    "candidate_sha256": digest,
                    "files": files,
                },
            },
            ensure_ascii=True,
        ).encode("ascii")
        self.assertGreater(len(escaped_body), 16 * 1024 * 1024)

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "large-unicode-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "5",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _req: httpx.Response(
                        200,
                        content=escaped_body,
                        headers={"content-type": "application/json"},
                    )
                ),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        resp = await client.post("/evaluator/score", content=b"tar-archive")
                        self.assertEqual(resp.status_code, 200, resp.text)
                        self.assertEqual(resp.json()["candidate_sha256"], digest)
                        retained_file = Path(folder) / "passing-candidates" / f"{digest}.json"
                        self.assertTrue(retained_file.is_file())
                        self.assertEqual(
                            json.loads(retained_file.read_text(encoding="utf-8"))["files"]["mod.rs"],
                            large_source,
                        )
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_evaluator_queue_cap_does_not_block_model_calls(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_scorer(request: httpx.Request) -> httpx.Response:
            body = request.read().decode()
            started.set()
            await release.wait()
            files = {"mod.rs": f"pub const X: usize = {body};\n"}
            digest = candidate_digest(files)
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "score": int(body),
                    "candidate_sha256": digest,
                    "retained_candidate": {
                        "schema_version": 1,
                        "candidate_sha256": digest,
                        "files": files,
                    },
                },
            )

        async def fast_model(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "id": "resp_1",
                    "object": "response",
                    "model": "gpt-6-astra",
                    "output_text": "ok",
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                },
            )

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "queue-isolation-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "100",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "1",
                "DUNGENESS_EVALUATOR_MAX_WAITERS": "16",
                "OPENAI_API_KEY": "synthetic-key",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            await runtime.client.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(slow_scorer),
                follow_redirects=False,
            )
            runtime.client = httpx.AsyncClient(
                transport=httpx.MockTransport(fast_model),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        # Fill 1 running slot + 16 waiting slots (17 active /evaluator/score requests).
                        running = asyncio.create_task(client.post("/evaluator/score", content=b"1"))
                        await asyncio.wait_for(started.wait(), timeout=3)
                        waiters = [
                            asyncio.create_task(client.post("/evaluator/score", content=str(i).encode()))
                            for i in range(2, 18)
                        ]
                        while len(runtime.evaluator._waiters) < 16:
                            await asyncio.sleep(0.01)

                        # 18th evaluation call is rejected immediately with 429 queue full.
                        overflow = await client.post("/evaluator/score", content=b"99")
                        self.assertEqual(overflow.status_code, 429)
                        self.assertIn("queue is full", overflow.json()["error"])

                        # Model calls remain completely unaffected (no 429 gateway_capacity).
                        model_resp = await client.post(
                            "/model/openai/v1/responses",
                            json={"model": "gpt-6-astra", "input": "ping"},
                        )
                        self.assertEqual(model_resp.status_code, 200, model_resp.text)

                        release.set()
                        all_evals = await asyncio.wait_for(
                            asyncio.gather(running, *waiters), timeout=5
                        )
                        self.assertTrue(all(r.status_code == 200 for r in all_evals))
            finally:
                release.set()
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_refunded_parallel_submission_stays_refunded_after_restart(self) -> None:
        a_started = asyncio.Event()
        b_done = asyncio.Event()

        async def parallel_refund_scorer(request: httpx.Request) -> httpx.Response:
            body = request.read()
            if body == b"bad-a":
                a_started.set()
                await b_done.wait()
                return httpx.Response(400, json={"error": "invalid candidate archive"})
            files = {"mod.rs": "pub fn build() {}\n"}
            digest = candidate_digest(files)
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "score": 100,
                    "candidate_sha256": digest,
                    "retained_candidate": {
                        "schema_version": 1,
                        "candidate_sha256": digest,
                        "files": files,
                    },
                },
            )

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "refund-restart-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "10",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "2",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(parallel_refund_scorer),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        req_a = asyncio.create_task(client.post("/evaluator/score", content=b"bad-a"))
                        await asyncio.wait_for(a_started.wait(), timeout=3)
                        req_b = await client.post("/evaluator/score", content=b"good-b")
                        self.assertEqual(req_b.status_code, 200)
                        b_done.set()
                        res_a = await asyncio.wait_for(req_a, timeout=3)
                        self.assertEqual(res_a.status_code, 400)
                        status = (await client.get("/evaluator/status")).json()
                        self.assertEqual(status["submissions_used"], 1)

                # Restarting UsageLedger must NOT resurrect the refunded submission from B's event.
                reloaded = UsageLedger("refund-restart-run", Path(folder))
                self.assertEqual(reloaded.evaluation["submissions_used"], 1)

                # Rebuilding purely from events.jsonl without summary.json also ends at 1.
                (Path(folder) / "summary.json").unlink()
                rebuilt = UsageLedger("refund-restart-run", Path(folder))
                self.assertEqual(rebuilt.evaluation["submissions_used"], 1)
            finally:
                b_done.set()
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_unset_max_submissions_uses_parser_default_200(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ)
            env.pop("DUNGENESS_MAX_SUBMISSIONS", None)
            env.update(
                {
                    "TESTBED_RUN_ID": "default-limit-run",
                    "TESTBED_USAGE_DIR": folder,
                    "DUNGENESS_EVALUATOR_PORT": "8090",
                }
            )
            with patch.dict(os.environ, env, clear=True):
                runtime = Gateway()
                try:
                    self.assertEqual(runtime.ledger.evaluation["submissions_limit"], 200)
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=gateway.app),
                            base_url="http://gateway",
                        ) as client:
                            status = (await client.get("/evaluator/status")).json()
                            self.assertEqual(status["submissions_limit"], 200)
                            self.assertEqual(status["submissions_remaining"], 200)
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()


    async def test_cancelled_inflight_evaluation_records_terminal_event_and_releases_slot(
        self,
    ) -> None:
        entered = asyncio.Event()

        async def blocking_scorer(_request: httpx.Request) -> httpx.Response:
            entered.set()
            await asyncio.Future()  # wait until cancelled

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "cancel-eval-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "5",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "1",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(blocking_scorer),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        task = asyncio.create_task(client.post("/evaluator/score", content=b"cancel-me"))
                        await asyncio.wait_for(entered.wait(), timeout=3)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        self.assertEqual(runtime.evaluator._active, 0)
                        events = [
                            json.loads(line)
                            for line in (Path(folder) / "events.jsonl").read_text().splitlines()
                            if line.strip()
                        ]
                        eval_statuses = [
                            e["data"]["status"]
                            for e in events
                            if e.get("source") == "evaluator"
                            and e.get("kind") == "evaluation.completed"
                        ]
                        self.assertEqual(eval_statuses, ["cancelled"])
                        self.assertIs(type(events[-1]["data"]["queue_wait_ms"]), int)
                        self.assertGreaterEqual(events[-1]["data"]["queue_wait_ms"], 0)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_queue_wait_ms_recorded_separately_from_duration_ms_across_outcomes(
        self,
    ) -> None:
        slot_entered = asyncio.Event()

        async def timed_scorer(request: httpx.Request) -> httpx.Response:
            body = request.read()
            if body == b"slow-first":
                slot_entered.set()
                await asyncio.sleep(0.15)
                files = {"mod.rs": "pub const A: usize = 1;\n"}
                digest = candidate_digest(files)
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "score": 100,
                        "candidate_sha256": digest,
                        "retained_candidate": {
                            "schema_version": 1,
                            "candidate_sha256": digest,
                            "files": files,
                        },
                    },
                )
            if body == b"queued-second":
                files = {"mod.rs": "pub const B: usize = 2;\n"}
                digest = candidate_digest(files)
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "score": 90,
                        "candidate_sha256": digest,
                        "retained_candidate": {
                            "schema_version": 1,
                            "candidate_sha256": digest,
                            "files": files,
                        },
                    },
                )
            if body == b"timeout-case":
                raise httpx.ReadTimeout("timed out")
            if body == b"upstream-500":
                return httpx.Response(500, json={"error": "boom"})
            if body == b"upstream-503":
                return httpx.Response(503, json={"error": "Evaluation cancelled."})
            raise httpx.ConnectError("connection lost")

        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "queue-wait-telemetry-run",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "6",
                "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "1",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(timed_scorer),
                follow_redirects=False,
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        t1 = asyncio.create_task(
                            client.post("/evaluator/score", content=b"slow-first")
                        )
                        await asyncio.wait_for(slot_entered.wait(), timeout=3)
                        t2 = asyncio.create_task(
                            client.post("/evaluator/score", content=b"queued-second")
                        )
                        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=3)
                        self.assertEqual(r1.status_code, 200)
                        self.assertEqual(r2.status_code, 200)
                        self.assertNotIn("queue_wait_ms", r1.json())
                        self.assertNotIn("queue_wait_ms", r2.json())

                        r_timeout = await client.post("/evaluator/score", content=b"timeout-case")
                        self.assertEqual(r_timeout.status_code, 504)
                        r_500 = await client.post("/evaluator/score", content=b"upstream-500")
                        self.assertEqual(r_500.status_code, 502)
                        r_503 = await client.post("/evaluator/score", content=b"upstream-503")
                        self.assertEqual(r_503.status_code, 502)
                        r_conn = await client.post("/evaluator/score", content=b"conn-err")
                        self.assertEqual(r_conn.status_code, 502)
                        # 7th call exceeds MAX_SUBMISSIONS=6 -> budget_rejected
                        r_budget = await client.post("/evaluator/score", content=b"budget-over")
                        self.assertEqual(r_budget.status_code, 429)

                events = [
                    json.loads(line)
                    for line in (Path(folder) / "events.jsonl").read_text().splitlines()
                    if line.strip()
                ]
                eval_events = [
                    e
                    for e in events
                    if e.get("source") == "evaluator"
                    and e.get("kind") == "evaluation.completed"
                ]
                self.assertEqual(
                    [e["data"]["status"] for e in eval_events],
                    ["ok", "ok", "timeout", "error", "error", "error", "budget_rejected"],
                )
                for ev in eval_events:
                    qwait = ev["data"]["queue_wait_ms"]
                    self.assertIs(type(qwait), int)
                    self.assertGreaterEqual(qwait, 0)

                first, second = eval_events[0]["data"], eval_events[1]["data"]
                # First request ran immediately (low queue wait, >= 100ms execution duration).
                self.assertLess(first["queue_wait_ms"], 100)
                self.assertGreaterEqual(first["duration_ms"], 100)
                # Second request waited for slot 1 (~150ms), then executed immediately (< 100ms).
                self.assertGreaterEqual(second["queue_wait_ms"], 100)
                self.assertLess(second["duration_ms"], 100)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

    async def test_explicit_null_retained_candidate_opt_out_and_filename_header(self) -> None:
        seen_headers: list[dict[str, str]] = []
        mode = {"omit_key": False}

        def scorer_transport(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            payload: dict[str, object] = {
                "status": "ok",
                "score": 12345,
                "candidate_sha256": "a" * 64,
                "note": "latency (ns, minimize)",
            }
            if not mode["omit_key"]:
                payload["retained_candidate"] = None
            return httpx.Response(200, json=payload)

        # Default (opt-out disabled): retained_candidate: null MUST still fail closed (502).
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "null-retained-default",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "5",
                "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "0",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(scorer_transport), follow_redirects=False
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        resp = await client.post("/evaluator/score", content=b"candidate")
                        self.assertEqual(resp.status_code, 502)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()

        # With DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED=1: explicit retained_candidate: null succeeds;
        # omitting the key completely still fails closed (502); valid X-Candidate-Filename forwards
        # while traversal header is rejected with 400 + refund.
        seen_headers.clear()
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ,
            {
                "TESTBED_RUN_ID": "null-retained-enabled",
                "TESTBED_USAGE_DIR": folder,
                "DUNGENESS_EVALUATOR_PORT": "8090",
                "DUNGENESS_MAX_SUBMISSIONS": "5",
                "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "1",
            },
        ):
            runtime = Gateway()
            await runtime.evaluator.aclose()
            runtime.evaluator.client = httpx.AsyncClient(
                transport=httpx.MockTransport(scorer_transport), follow_redirects=False
            )
            try:
                with patch.object(gateway, "gateway", runtime):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=gateway.app),
                        base_url="http://gateway",
                    ) as client:
                        ok_resp = await client.post(
                            "/evaluator/score",
                            content=b"candidate-bytes",
                            headers={"x-candidate-filename": "src/lib.rs"},
                        )
                        self.assertEqual(ok_resp.status_code, 200)
                        self.assertEqual(ok_resp.json()["score"], 12345)
                        self.assertEqual(seen_headers[-1].get("x-candidate-filename"), "src/lib.rs")
                        self.assertFalse((Path(folder) / "passing-candidates").exists())

                        # Traversal header rejected with 400 and refunded.
                        bad_hdr = await client.post(
                            "/evaluator/score",
                            content=b"candidate-bytes",
                            headers={"x-candidate-filename": "../escape.rs"},
                        )
                        self.assertEqual(bad_hdr.status_code, 400)
                        status_now = (await client.get("/evaluator/status")).json()
                        self.assertEqual(status_now["submissions_used"], 1)

                        # Missing retained_candidate key entirely still fails closed (502).
                        mode["omit_key"] = True
                        missing_key = await client.post("/evaluator/score", content=b"candidate-2")
                        self.assertEqual(missing_key.status_code, 502)
            finally:
                await runtime.evaluator.aclose()
                await runtime.client.aclose()


if __name__ == "__main__":
    unittest.main()
