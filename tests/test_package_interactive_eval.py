"""Unit tests for the interactive package evaluator bridge, engine, and gateway integration."""
from __future__ import annotations

import asyncio
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "services/gateway"))

from dungeness.package.bridge import BRIDGE_SCRIPT, EVALUATE_CLI
from dungeness.package.engine import (
    EvalCancelled,
    HostEvalDispatcher,
    MAX_DETAIL_CHARS,
    ResearchEvalBackend,
    ScoreEvalBackend,
    atomic_write_json,
    extract_stage_detail,
    make_eval_backend,
    make_eval_engine,
    unpack_candidate_upload,
)


def _make_tar(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    """Create an uncompressed tar. kind in {'file', 'dir', 'symlink', 'hardlink'}."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = (data or b"target").decode("utf-8")
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = (data or b"target").decode("utf-8")
                tar.addfile(info)
            else:
                assert data is not None
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class UnpackAndDetailTests(unittest.TestCase):
    def test_tar_unpack_accepts_valid_and_rejects_traversal_links_and_case_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_tar = _make_tar([
                ("src", None, "dir"),
                ("src/Main.lean", b"def x := 1\n", "file"),
            ])
            files, digest = unpack_candidate_upload(
                valid_tar, "application/x-tar", "submission", root / "ok"
            )
            self.assertEqual(len(digest), 64)
            self.assertIn("submission/src/Main.lean", files)
            self.assertEqual((root / "ok/src/Main.lean").read_bytes(), b"def x := 1\n")

            # Path traversal rejected before writing anything.
            bad_trav = _make_tar([("../escape.lean", b"evil", "file")])
            with self.assertRaisesRegex(ValueError, "traversal"):
                unpack_candidate_upload(bad_trav, "application/x-tar", "submission", root / "t1")
            self.assertFalse((root / "t1").exists())

            # Symlink rejected.
            bad_sym = _make_tar([("link.lean", b"/etc/passwd", "symlink")])
            with self.assertRaisesRegex(ValueError, "symlink"):
                unpack_candidate_upload(bad_sym, "application/x-tar", "submission", root / "t2")

            # Hardlink rejected.
            bad_lnk = _make_tar([("a.lean", b"x", "file"), ("b.lean", b"a.lean", "hardlink")])
            with self.assertRaisesRegex(ValueError, "hardlink"):
                unpack_candidate_upload(bad_lnk, "application/x-tar", "submission", root / "t3")

            # Case-only collision rejected (macOS safety).
            bad_case = _make_tar([("Foo.lean", b"1", "file"), ("foo.lean", b"2", "file")])
            with self.assertRaisesRegex(ValueError, "case-colliding"):
                unpack_candidate_upload(bad_case, "application/x-tar", "submission", root / "t4")
            self.assertFalse((root / "t4").exists())

            # Case-only dir/file collision rejected.
            bad_dir_case = _make_tar([("Dir", None, "dir"), ("dir", b"file", "file")])
            with self.assertRaisesRegex(ValueError, "case-colliding"):
                unpack_candidate_upload(bad_dir_case, "application/x-tar", "submission", root / "t5")

    def test_octet_stream_single_file_handling_preserves_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # With X-Candidate-Filename header: placed under validated relative filename.
            files, _ = unpack_candidate_upload(
                b"fn main() {}",
                "application/octet-stream",
                "submission",
                root / "hdr",
                filename="src/lib.rs",
            )
            self.assertIn("submission/src/lib.rs", files)
            self.assertTrue((root / "hdr/src/lib.rs").is_file())

            # Directory candidate without filename header is rejected cleanly (never saved as dir name).
            with self.assertRaisesRegex(ValueError, "tar archive"):
                unpack_candidate_upload(
                    b"raw",
                    "application/octet-stream",
                    "submission",
                    root / "nofilename",
                )

            # Single-file candidate_path with suffix works without filename header.
            files2, _ = unpack_candidate_upload(
                b"42\n",
                "application/octet-stream",
                "answer.txt",
                root / "single",
            )
            self.assertIn("answer.txt/answer.txt", files2)

    def test_extract_stage_detail_bounded_and_never_reads_scorer_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            (logs / "001-candidate.log").write_text("C" * (MAX_DETAIL_CHARS + 500), encoding="utf-8")
            (logs / "002-scorer.log").write_text("SECRET_SCORER_INTERNALS", encoding="utf-8")

            detail = extract_stage_detail(
                logs, {"status": "invalid", "reason": "candidate_build_failed"}
            )
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(len(detail), MAX_DETAIL_CHARS)

            # Non-candidate failure reads protected-stage log only, NEVER scorer log.
            self.assertIsNone(
                extract_stage_detail(logs, {"status": "invalid", "reason": "proof_failed"})
            )
            (logs / "003-protected-stage.log").write_text("proof error line 12\n", encoding="utf-8")
            self.assertEqual(
                extract_stage_detail(logs, {"status": "invalid", "reason": "proof_failed"}),
                "proof error line 12",
            )
            # Passing evaluation never emits detail.
            self.assertIsNone(extract_stage_detail(logs, {"status": "evaluated", "score": 10}))


class EvaluateCliAndBackendTests(unittest.TestCase):
    def test_evaluate_cli_packs_single_file_and_resolves_long_timeout(self) -> None:
        ns: dict[str, object] = {}
        exec(compile(EVALUATE_CLI, "<evaluate>", "exec"), ns)
        pack_candidate = ns["pack_candidate"]
        resolve_client_timeout = ns["resolve_client_timeout"]

        # Dynamic timeout > 4 hours (no arbitrary 14400s cap!).
        self.assertEqual(
            resolve_client_timeout({"OPENRSI_EVALUATE_TIMEOUT_SECONDS": "25000"}),
            25000.0,
        )
        self.assertEqual(
            resolve_client_timeout({"DUNGENESS_AGENT_TIMEOUT_SEC": "21600"}),
            22200.0,
        )
        self.assertIsNone(resolve_client_timeout({}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "submission"
            (sub / "nested").mkdir(parents=True)
            f = sub / "nested/lib.rs"
            f.write_text("pub fn f() {}\n", encoding="utf-8")
            raw, ctype = pack_candidate(f, candidate_root=sub)
            self.assertEqual(ctype, "application/x-tar")
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
                self.assertEqual(tar.getnames(), ["nested/lib.rs"])

    def test_eval_backend_factory_and_research_slot_fail_closed(self) -> None:
        backend = make_eval_backend(
            "research",
            author=None,
            checks=None,
            evaluator_image="sha256:" + "a" * 64,
            evaluator_policy={},
            env={},
            container_registry=set(),
            registry_lock=threading.Lock(),
        )
        self.assertIsInstance(backend, ResearchEvalBackend)
        with self.assertRaisesRegex(ValueError, "evaluator.research"):
            backend.evaluate(Path("/tmp"), Path("/tmp"), "a" * 64, threading.Event())

    def test_cancellable_eval_engine_cancels_subprocess_and_force_removes_containers(self) -> None:
        removed: list[list[str]] = []

        class FakeAuthor:
            class CheckError(ValueError):
                pass

            @staticmethod
            def run_command(argv, timeout=15):
                removed.append(list(argv))
                return 0, ""

        class FakeBaseChecks:
            def __init__(self, author, env, output):
                self.author = author
                self.env = env
                self.output = Path(output)
                self.logs = self.output / "logs"
                self.logs.mkdir(parents=True, exist_ok=True)
                self.log_count = 0

            def create(self, image, argv, mounts, workdir, limit, env=None,
                       user="10000:10000", interactive=False, network="none"):
                self.last_env = env
                return "eval-container-123"

            def _remove_container(self, *args, failed=False, **kwargs):
                pass

        class FakeChecksModule:
            DockerChecks = FakeBaseChecks

        with tempfile.TemporaryDirectory() as tmp:
            cancel = threading.Event()
            registry: set[str] = set()
            lock = threading.Lock()
            engine = make_eval_engine(
                FakeChecksModule,
                FakeAuthor,
                {"limits": {}},
                Path(tmp),
                cancel_event=cancel,
                container_registry=registry,
                registry_lock=lock,
            )
            name = engine.create("img", ["sleep", "30"], [], "/work", {}, env={"STAGE": "1"})
            self.assertEqual(engine.last_env, {"STAGE": "1"})
            self.assertIn(name, registry)
            timer = threading.Timer(0.15, cancel.set)
            timer.start()
            try:
                with self.assertRaises(EvalCancelled):
                    engine.command(
                        "candidate",
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        30,
                    )
            finally:
                timer.cancel()
            self.assertEqual(registry, set())
            self.assertIn(["docker", "rm", "-f", "eval-container-123"], removed)

    def test_dispatcher_handles_valid_invalid_cancel_and_survives_backend_exception(self) -> None:
        class FakeChecks:
            from contextlib import contextmanager

            @staticmethod
            @contextmanager
            def docker_scratch(prefix, get_engine, *, dir=None):
                with tempfile.TemporaryDirectory(prefix=prefix, dir=dir) as tmp:
                    yield Path(tmp)

        calls = {"n": 0}

        class FlakyBackend:
            mode = "score"

            def evaluate(self, candidate_dir, eval_root, candidate_sha256, cancel_event, *, on_engine=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("transient disk error")
                return {
                    "status": "ok",
                    "valid": True,
                    "score": 777,
                    "candidate_sha256": candidate_sha256,
                    "retained_candidate": None,
                    "note": "latency (ns, minimize)",
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = root / "channel"
            dispatcher = HostEvalDispatcher(
                author=None,
                checks=FakeChecks,
                backend=FlakyBackend(),
                relative="submission",
                channel_dir=channel,
                scratch_root=root / "scratch",
                max_parallel=2,
                max_source_bytes=1024 * 1024,
                container_registry=set(),
                registry_lock=threading.Lock(),
            )
            dispatcher.start()
            try:
                tar_bytes = _make_tar([("sol.txt", b"hello\n", "file")])

                def send_req(req_id: str, body: bytes) -> dict:
                    (channel / "requests" / f"{req_id}.body").write_bytes(body)
                    atomic_write_json(
                        channel / "requests" / f"{req_id}.json",
                        {"req_id": req_id, "content_type": "application/x-tar"},
                    )
                    resp_path = channel / "responses" / f"{req_id}.json"
                    deadline = time.monotonic() + 5.0
                    while not resp_path.exists():
                        self.assertLess(time.monotonic(), deadline, f"timed out waiting for {req_id}")
                        time.sleep(0.02)
                    return json.loads(resp_path.read_text(encoding="utf-8"))

                # Request 1 raises OSError inside backend -> returns 502 AND worker thread stays alive!
                r1 = send_req("1" * 32, tar_bytes)
                self.assertEqual(r1["status_code"], 502)

                # Request 2 succeeds on the same dispatcher!
                r2 = send_req("2" * 32, tar_bytes)
                self.assertEqual(r2["status_code"], 200)
                self.assertEqual(r2["body"]["score"], 777)
                self.assertIsNone(r2["body"]["retained_candidate"])

                # Request 3 with malformed tar -> 400!
                r3 = send_req("3" * 32, b"not-a-tar")
                self.assertEqual(r3["status_code"], 400)
            finally:
                dispatcher.shutdown()


class GatewayToBridgeRoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_evaluator_to_bridge_to_host_dispatcher_single_ordered_ledger(self) -> None:
        # Import gateway with offline test defaults.
        sys.path.insert(0, str(REPO / "services/gateway/tests"))
        import test_gateway  # noqa: F401
        import gateway
        from gateway_runtime import Gateway

        bridge_ns: dict[str, object] = {}
        exec(compile(BRIDGE_SCRIPT, "<bridge.py>", "exec"), bridge_ns)
        make_handler = bridge_ns["make_handler"]

        class FakeChecks:
            from contextlib import contextmanager

            @staticmethod
            @contextmanager
            def docker_scratch(prefix, get_engine, *, dir=None):
                with tempfile.TemporaryDirectory(prefix=prefix, dir=dir) as tmp:
                    yield Path(tmp)

        started = threading.Event()
        cancelled = threading.Event()

        class MockScoreBackend:
            mode = "score"

            def evaluate(self, candidate_dir, eval_root, candidate_sha256, cancel_event, *, on_engine=None):
                text = (candidate_dir / "sol.txt").read_text(encoding="utf-8").strip()
                if text == "slow":
                    started.set()
                    if cancel_event.wait(timeout=5):
                        cancelled.set()
                        raise EvalCancelled("Interactive evaluation cancelled.")
                    raise TimeoutError("Expected shutdown to cancel scoring")
                if text == "bad":
                    return {
                        "status": "invalid",
                        "valid": False,
                        "score": None,
                        "reason": "candidate_build_failed",
                        "detail": "syntax error on line 1",
                        "candidate_sha256": candidate_sha256,
                        "retained_candidate": None,
                        "note": "latency (ns, minimize)",
                    }
                return {
                    "status": "ok",
                    "valid": True,
                    "score": int(text),
                    "metrics": {"latency_ns": int(text)},
                    "candidate_sha256": candidate_sha256,
                    "retained_candidate": None,
                    "note": "latency (ns, minimize)",
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = root / "channel"
            usage_dir = root / "usage"
            usage_dir.mkdir(mode=0o700)

            dispatcher = HostEvalDispatcher(
                author=None,
                checks=FakeChecks,
                backend=MockScoreBackend(),
                relative="submission",
                channel_dir=channel,
                scratch_root=root / "scratch",
                max_parallel=2,
                max_source_bytes=1024 * 1024,
                container_registry=set(),
                registry_lock=threading.Lock(),
            )
            dispatcher.start()

            try:
                server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(channel, 1024 * 1024))
            except PermissionError:
                dispatcher.shutdown()
                self.skipTest("Loopback socket bind not permitted in this sandbox")
            port = server.server_address[1]
            server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            server_thread.start()

            try:
                # Route gateway_evaluator's http://dev-scorer:<port>/score -> 127.0.0.1:<port>/score.
                real_client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10.0)

                class LoopbackRedirectTransport(httpx.AsyncBaseTransport):
                    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                        url = request.url.copy_with(host="127.0.0.1", port=port)
                        body = await request.aread()
                        resp = await real_client.request(
                            request.method,
                            str(url),
                            content=body,
                            headers=dict(request.headers),
                        )
                        return resp

                with patch.dict(
                    os.environ,
                    {
                        "TESTBED_RUN_ID": "bridge-roundtrip-run",
                        "TESTBED_USAGE_DIR": str(usage_dir),
                        "DUNGENESS_EVALUATOR_PORT": str(port),
                        "DUNGENESS_MAX_SUBMISSIONS": "4",
                        "DUNGENESS_MAX_PARALLEL_EVALUATIONS": "2",
                        "DUNGENESS_EVALUATOR_DIRECTION": "minimize",
                        "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "1",
                    },
                ):
                    runtime = Gateway()
                    await runtime.evaluator.aclose()
                    runtime.evaluator.client = httpx.AsyncClient(
                        transport=LoopbackRedirectTransport(),
                        follow_redirects=False,
                        timeout=10.0,
                    )
                    try:
                        with patch.object(gateway, "gateway", runtime):
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=gateway.app),
                                base_url="http://gateway",
                            ) as client:
                                # 1. Check /evaluator/status
                                st = await client.get("/evaluator/status")
                                self.assertEqual(st.status_code, 200)
                                self.assertEqual(st.json()["submissions_limit"], 4)

                                # 2. Malformed tar -> 400 + refunded
                                r_bad_tar = await client.post(
                                    "/evaluator/score",
                                    content=b"corrupt",
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(r_bad_tar.status_code, 400)
                                self.assertEqual(
                                    (await client.get("/evaluator/status")).json()["submissions_used"],
                                    0,
                                )

                                # 3. Invalid candidate -> 200 with status="invalid", detail, reason
                                r_inv = await client.post(
                                    "/evaluator/score",
                                    content=_make_tar([("sol.txt", b"bad\n", "file")]),
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(r_inv.status_code, 200)
                                inv_json = r_inv.json()
                                self.assertEqual(inv_json["status"], "invalid")
                                self.assertEqual(inv_json["reason"], "candidate_build_failed")
                                self.assertIn("syntax error", inv_json["detail"])

                                # 4. Valid candidate -> 200 with score=500, retained_candidate: null accepted
                                r_ok = await client.post(
                                    "/evaluator/score",
                                    content=_make_tar([("sol.txt", b"500\n", "file")]),
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(r_ok.status_code, 200)
                                self.assertEqual(r_ok.json()["score"], 500)
                                self.assertEqual(r_ok.json()["submissions_remaining"], 2)

                                # 5. Better valid candidate -> best_score updates to 300
                                r_ok2 = await client.post(
                                    "/evaluator/score",
                                    content=_make_tar([("sol.txt", b"300\n", "file")]),
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(r_ok2.status_code, 200)
                                self.assertEqual(r_ok2.json()["score"], 300)
                                self.assertEqual(r_ok2.json()["submissions_remaining"], 1)

                                # Harness exit shuts down the dispatcher during scoring.
                                pending = asyncio.create_task(client.post(
                                    "/evaluator/score",
                                    content=_make_tar([("sol.txt", b"slow", "file")]),
                                    headers={"content-type": "application/x-tar"},
                                ))
                                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                                await asyncio.to_thread(dispatcher.shutdown)
                                response = await asyncio.wait_for(pending, timeout=3)
                                self.assertTrue(cancelled.is_set())
                                self.assertEqual(response.status_code, 499)
                                self.assertEqual(runtime.evaluator._active, 0)

                                # The cancelled request was dispatched, so it still counts.
                                r_cap = await client.post(
                                    "/evaluator/score",
                                    content=_make_tar([("sol.txt", b"100\n", "file")]),
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(r_cap.status_code, 429)

                        # Verify single ordered ledger in usage/events.jsonl!
                        events = [
                            json.loads(line)
                            for line in (usage_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                            if line.strip()
                        ]
                        seqs = [e["sequence"] for e in events if e.get("sequence") is not None]
                        self.assertEqual(seqs, sorted(seqs))
                        eval_completed = [
                            e for e in events
                            if e.get("source") == "evaluator" and e.get("kind") == "evaluation.completed"
                        ]
                        self.assertEqual(
                            [(e["data"]["status"], e["data"].get("score")) for e in eval_completed],
                            [("invalid", None), ("ok", 500), ("ok", 300), ("cancelled", None),
                             ("budget_rejected", None)],
                        )
                        summary = json.loads((usage_dir / "summary.json").read_text(encoding="utf-8"))
                        self.assertEqual(summary["evaluation"]["submissions_used"], 4)
                        self.assertEqual(summary["evaluation"]["best_score"], 300)
                    finally:
                        await runtime.evaluator.aclose()
                        await runtime.client.aclose()
                        await real_client.aclose()
            finally:
                server.shutdown()
                server.server_close()
                dispatcher.shutdown()


if __name__ == "__main__":
    unittest.main()
