"""Offline unit tests for FrontierCS-2-style split dev/final evaluation and final selection."""
from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "services/gateway"))
sys.path.insert(0, str(REPO / "services/gateway/tests"))
sys.path.insert(0, str(REPO / "tests"))

from dungeness.package.candidates import (
    MAX_RETAINED_CANDIDATE_BYTES,
    PACKAGE_DIGEST_FORMAT,
    atomic_write_json,
    build_retained_candidate,
    digest_files,
    materialize_retained_candidate,
)
from dungeness.package.engine import (
    HostEvalDispatcher,
    ScoreEvalBackend,
    make_eval_backend,
    unpack_candidate_upload,
)
from dungeness.package.runner import (
    _read_frozen_selection,
    _replace_candidate_snapshot,
    build_gateway_environment,
    load_verified_tools,
    main as run_package_main,
    make_final_score_engine,
    run_package,
    validate_interactive_policy,
    validate_package_spec,
)
from test_package_runner import HEX_ZERO, IMG_A, _base_spec, _make_fake_problem, _make_fake_tools

EXPECTED_CAPABILITIES = [
    "command-harness-v1",
    "run-model-access-v1",
    "actual-spend-admission-v1",
    "bounded-token-admission-v1",
    "priced-model-requests-v1",
    "cache-duration-accounting-v1",
    "command-exit-status-v1",
    "rejected-request-accounting-v1",
    "assigned-problem-service-v1",
    "optional-model-token-limit-v1",
    "declarative-scaffolds-v2",
    "model-provider-registry-v1",
    "model-credential-inputs-v1",
    "validated-access-selection-v1",
    "google-native-protocol-v1",
    "gateway-mediated-evaluator-v1",
    "package-runner-v1",
    "package-interactive-eval-v1",
    "package-split-dev-final-v1",
    "package-explicit-final-select-v1",
]


def _make_tar(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class RuntimeContractCapabilityTests(unittest.TestCase):
    def test_runtime_contract_advertises_expected_20_capabilities(self) -> None:
        contract = json.loads((REPO / "runtime-contract.json").read_text(encoding="utf-8"))
        caps = contract["capabilities"]
        self.assertEqual(len(caps), 20)
        self.assertEqual(len(caps), len(set(caps)))
        self.assertEqual(caps, EXPECTED_CAPABILITIES)
        self.assertTrue({"package-split-dev-final-v1", "package-explicit-final-select-v1"} <= set(caps))


class GatewaySelectFinalIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_final_route_and_pool_isolation(self) -> None:
        import test_gateway  # noqa: F401
        import gateway
        from gateway_security import (
            MAX_ACTIVE_REQUESTS,
            MAX_ACTIVE_SELECT_FINAL_REQUESTS,
            MAX_SELECT_FINAL_REQUEST_BYTES,
            RequestBoundsMiddleware,
        )

        self.assertEqual(gateway.instrumentation_route("/evaluator/select-final"), "/evaluator/select-final")
        route_paths = {getattr(r, "path", None) for r in gateway.app.routes}
        self.assertIn("/evaluator/select-final", route_paths)

        async def ok_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        async def call_mw(mw, path: str, body: bytes = b"") -> int:
            sent: list[dict] = []
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            await mw({"type": "http", "path": path, "method": "POST", "headers": []}, receive, send)
            return sent[0]["status"]

        mw = RequestBoundsMiddleware(ok_app)

        # Saturated model pool does not block final selection.
        mw.active = MAX_ACTIVE_REQUESTS
        self.assertEqual(await call_mw(mw, "/model/openai/v1/responses", b"{}"), 429)
        self.assertEqual(await call_mw(mw, "/evaluator/select-final", b"{}"), 200)
        mw.active = 0

        # Saturated select-final pool rejects with 429 without starving model calls.
        mw.select_final_active = MAX_ACTIVE_SELECT_FINAL_REQUESTS
        self.assertEqual(await call_mw(mw, "/evaluator/select-final", b"{}"), 429)
        self.assertEqual(await call_mw(mw, "/model/openai/v1/responses", b"{}"), 200)
        mw.select_final_active = 0

        # Tight body cap on select-final (16 KiB).
        self.assertEqual(
            await call_mw(mw, "/evaluator/select-final", b"x" * (MAX_SELECT_FINAL_REQUEST_BYTES + 1)),
            413,
        )


class ExplicitFinalSelectionAndRetentionTests(unittest.IsolatedAsyncioTestCase):
    def test_gateway_evaluator_ast_never_imports_or_calls_tarfile(self) -> None:
        source_path = REPO / "services/gateway/gateway_evaluator.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "tarfile")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module or "", "tarfile")
            elif isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "tarfile")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "tarfile")

    def test_score_eval_backend_retains_canonical_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "tools"
            tools_sha = _make_fake_tools(tools_dir)
            author, checks, _ = load_verified_tools(tools_dir, tools_sha)

            tar_bytes = _make_tar([("sol.txt", b"123\n"), ("weights.bin", b"\x00\xff\xfe\x80")])
            cand_dir = root / "unpacked"
            files, upload_sha = unpack_candidate_upload(tar_bytes, "application/x-tar", "submission", cand_dir)
            self.assertEqual(upload_sha, digest_files(files))

            backend = make_eval_backend(
                "dev",
                author=author,
                checks=checks,
                evaluator_image=IMG_A,
                evaluator_policy={"candidate_path": "submission", "build": ["python", "/b.py"], "score": ["python", "/s.py"]},
                env={"score": {"name": "ler", "direction": "minimize"}, "limits": {}},
                container_registry=set(),
                registry_lock=threading.Lock(),
            )
            self.assertIsInstance(backend, ScoreEvalBackend)
            eval_root = root / "eval"
            eval_root.mkdir()
            payload = backend.evaluate(cand_dir, eval_root, upload_sha, threading.Event())
            self.assertEqual(payload["status"], "ok")
            retained = payload["retained_candidate"]
            self.assertEqual(retained["digest_format"], PACKAGE_DIGEST_FORMAT)
            self.assertEqual(retained["candidate_sha256"], upload_sha)

            from gateway_evaluator import validate_and_retain_candidate

            usage_dir = root / "usage"
            usage_dir.mkdir(mode=0o700)
            validate_and_retain_candidate(usage_dir, retained, upload_sha)
            saved_doc = json.loads((usage_dir / "passing-candidates" / f"{upload_sha}.json").read_text(encoding="utf-8"))
            mat_dir = root / "materialized"
            _, mat_sha = materialize_retained_candidate(saved_doc, mat_dir, "submission", upload_sha)
            self.assertEqual(mat_sha, upload_sha)
            self.assertEqual((mat_dir / "sol.txt").read_bytes(), b"123\n")
            self.assertEqual((mat_dir / "weights.bin").read_bytes(), b"\x00\xff\xfe\x80")

    async def test_select_final_validation_audit_log_and_locking(self) -> None:
        import test_gateway  # noqa: F401
        import gateway
        from gateway_runtime import Gateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            usage_dir = root / "usage"
            usage_dir.mkdir(mode=0o700)

            cand1_dir = root / "c1"
            cand1_dir.mkdir()
            (cand1_dir / "sol.txt").write_text("100\n", encoding="utf-8")
            retained_1 = build_retained_candidate(cand1_dir, "submission")
            sha_1 = retained_1["candidate_sha256"]

            cand2_dir = root / "c2"
            cand2_dir.mkdir()
            (cand2_dir / "sol.txt").write_text("50\n", encoding="utf-8")
            retained_2 = build_retained_candidate(cand2_dir, "submission")
            sha_2 = retained_2["candidate_sha256"]

            def scorer_transport(request: httpx.Request) -> httpx.Response:
                if request.read() == b"c1":
                    return httpx.Response(200, json={"status": "ok", "score": 100, "candidate_sha256": sha_1, "retained_candidate": retained_1})
                return httpx.Response(200, json={"status": "ok", "score": 50, "candidate_sha256": sha_2, "retained_candidate": retained_2})

            with patch.dict(
                os.environ,
                {
                    "TESTBED_RUN_ID": "select-final-run",
                    "TESTBED_USAGE_DIR": str(usage_dir),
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
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gateway") as client:
                            self.assertEqual((await client.post("/evaluator/score", content=b"c1")).status_code, 200)
                            self.assertEqual((await client.post("/evaluator/score", content=b"c2")).status_code, 200)

                            # Input validation checks.
                            self.assertEqual(
                                (await client.post("/evaluator/select-final?extra=1", json={"candidate_sha256": sha_1})).status_code,
                                400,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", content=b"{}", headers={"content-type": "text/plain"})).status_code,
                                400,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", content=b"{not-json", headers={"content-type": "application/json"})).status_code,
                                400,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "unexpected": 1})).status_code,
                                400,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": "not-a-sha"})).status_code,
                                400,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": "yes"})).status_code,
                                400,
                            )

                            # Unknown digest returns 404.
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": "f" * 64, "finalize": False})).status_code,
                                404,
                            )
                            # Mutable selection, then finalized selection, then locked 409 and idempotent 200.
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": False})).status_code,
                                200,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_2, "finalize": True})).status_code,
                                200,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})).status_code,
                                409,
                            )
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_2, "finalize": True})).status_code,
                                200,
                            )
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()

            # Verify persisted selection.json and audit log in usage/events.jsonl.
            selection_doc = json.loads((usage_dir / "final-submission" / "selection.json").read_text(encoding="utf-8"))
            self.assertEqual(selection_doc["run_id"], "select-final-run")
            self.assertEqual(selection_doc["candidate_sha256"], sha_2)
            self.assertTrue(selection_doc["finalize"])
            self.assertEqual(selection_doc["digest_format"], PACKAGE_DIGEST_FORMAT)

            events = [
                json.loads(line)
                for line in (usage_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            select_events = [e for e in events if e.get("kind") == "evaluation.final_selected"]
            self.assertEqual(len(select_events), 2)
            self.assertEqual(
                [(e["data"]["operation"], e["data"]["candidate_sha256"], e["data"]["finalize"]) for e in select_events],
                [("select_final", sha_1, False), ("select_final", sha_2, True)],
            )

    async def test_select_final_rejects_symlinks_and_tampered_storage(self) -> None:
        import test_gateway  # noqa: F401
        import gateway
        from gateway_runtime import Gateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            usage_dir = root / "usage"
            usage_dir.mkdir(mode=0o700)

            cand_dir = root / "c1"
            cand_dir.mkdir()
            (cand_dir / "sol.txt").write_text("42\n", encoding="utf-8")
            retained = build_retained_candidate(cand_dir, "submission")
            sha = retained["candidate_sha256"]

            passing_dir = usage_dir / "passing-candidates"
            passing_dir.mkdir(mode=0o700)
            outside = root / "outside.json"
            outside.write_text(json.dumps(retained), encoding="utf-8")

            with patch.dict(
                os.environ,
                {
                    "TESTBED_RUN_ID": "symlink-safety-run",
                    "TESTBED_USAGE_DIR": str(usage_dir),
                    "DUNGENESS_EVALUATOR_PORT": "8090",
                    "DUNGENESS_MAX_SUBMISSIONS": "5",
                    "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "0",
                },
            ):
                runtime = Gateway()
                await runtime.evaluator.aclose()
                runtime.evaluator.client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})),
                    follow_redirects=False,
                )
                try:
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gateway") as client:
                            # Symlinked retained candidate file must be rejected with 409.
                            retained_link = passing_dir / f"{sha}.json"
                            retained_link.symlink_to(outside)
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha, "finalize": True})).status_code,
                                409,
                            )
                            retained_link.unlink()

                            # Replace with real file, then symlink final-submission/selection.json -> 409.
                            retained_link.write_text(json.dumps(retained), encoding="utf-8")
                            sel_dir = usage_dir / "final-submission"
                            sel_dir.mkdir(mode=0o700)
                            sel_link = sel_dir / "selection.json"
                            sel_link.symlink_to(outside)
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha, "finalize": True})).status_code,
                                409,
                            )
                            # Runner frozen-selection reader must also reject symlinked selection.json.
                            with self.assertRaisesRegex(ValueError, "symlink"):
                                _read_frozen_selection(usage_dir, "symlink-safety-run")
                            sel_link.unlink()

                            # Symlinked final-submission directory must also be rejected.
                            sel_dir.rmdir()
                            sel_dir.symlink_to(root)
                            self.assertEqual(
                                (await client.post("/evaluator/select-final", json={"candidate_sha256": sha, "finalize": True})).status_code,
                                409,
                            )
                            with self.assertRaisesRegex(ValueError, "symlink"):
                                _read_frozen_selection(usage_dir, "symlink-safety-run")
                            sel_dir.unlink()
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()


class SplitPhasePackageRunnerTests(unittest.TestCase):
    def test_phase_validation_rejects_unknown_phase_and_missing_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)
            prob_dir = root / "problem"
            source_sha = _make_fake_problem(prob_dir)
            harness_dir = root / "harness"
            harness_dir.mkdir()
            (harness_dir / "harness.json").write_text(
                json.dumps({"kind": "harness", "execution": {"entrypoint": ["python", "/run.py"]}}),
                encoding="utf-8",
            )
            missing_output = root / "does-not-exist"
            spec = _base_spec(
                source=prob_dir, source_sha=source_sha, tools=tools_dir,
                tools_sha=tools_sha, harness_dir=harness_dir, output=missing_output,
            )
            spec_path = root / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Unsupported run-package phase"):
                run_package(spec, phase="bogus-phase")

            self.assertEqual(run_package_main([str(spec_path), "--phase", "bogus-phase"]), 2)

            with self.assertRaisesRegex(ValueError, "must already exist"):
                run_package(spec, phase="final-score")

    def test_dev_mode_allows_final_scorer_env_while_blocking_reserved_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = _base_spec(
                source=root / "prob", source_sha=HEX_ZERO, tools=root / "tools",
                tools_sha=HEX_ZERO, harness_dir=root / "harness", output=root / "out",
            )
            defn = {"evaluator": {"candidate_path": "submission", "build": ["python", "/b.py"], "score": ["python", "/s.py"]}}

            for mode_cfg in ({}, {"mode": "score"}, {"mode": "research"}):
                bad = json.loads(json.dumps(base))
                bad["interactive_evaluation"] = {"enabled": True, **mode_cfg}
                bad["final_scorer_env"] = {"FINAL_TEST_SEED": "seed-999"}
                with self.assertRaisesRegex(ValueError, "final_scorer_env"):
                    validate_package_spec(bad)

            for reserved_key in ("OPENRSI_SECRET", "DUNGENESS_TOKEN", "TESTBED_KEY", "LD_PRELOAD", "PATH"):
                bad_res = json.loads(json.dumps(base))
                bad_res["interactive_evaluation"] = {"enabled": True, "mode": "dev"}
                bad_res["final_scorer_env"] = {reserved_key: "bad"}
                with self.assertRaisesRegex(ValueError, "Reserved"):
                    validate_package_spec(bad_res)

            ok_dev = json.loads(json.dumps(base))
            ok_dev["interactive_evaluation"] = {"enabled": True, "mode": "dev", "require_explicit_selection": True}
            ok_dev["final_scorer_env"] = {"FINAL_TEST_SEED": "seed-2026-final"}
            validated = validate_package_spec(ok_dev)
            validate_interactive_policy(defn, validated)
            gw_env = build_gateway_environment(validated, env={"score": {"direction": "minimize"}}, evaluator_port=8090)
            self.assertEqual(gw_env["DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED"], "0")

    def test_split_phases_harness_then_final_score_and_selection_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)
            prob_dir = root / "problem"
            source_sha = _make_fake_problem(prob_dir)
            harness_dir = root / "harness"
            harness_dir.mkdir()
            (harness_dir / "harness.json").write_text(
                json.dumps({"kind": "harness", "execution": {"entrypoint": ["python", "/run.py"]}}),
                encoding="utf-8",
            )
            output_dir = root / "output"
            spec = _base_spec(
                source=prob_dir, source_sha=source_sha, tools=tools_dir,
                tools_sha=tools_sha, harness_dir=harness_dir, output=output_dir,
            )
            spec["interactive_evaluation"] = {"enabled": False, "mode": "dev", "require_explicit_selection": True}
            spec["final_scorer_env"] = {"FINAL_TEST_SEED": "final-seed-42"}
            author, checks, _ = load_verified_tools(tools_dir, tools_sha)

            def fake_docker(*args, timeout=60):
                if args[:2] == ("image", "inspect"):
                    return json.dumps([{"Id": args[2], "Os": "linux", "Architecture": "arm64", "Config": {}}])
                if args[:1] == ("inspect",):
                    return json.dumps({"Running": False, "Error": "", "ExitCode": 0})
                return ""

            scored_calls: list[dict] = []

            def fake_score(a, engine, image, policy, candidate_dir, stage, env):
                text = (Path(candidate_dir) / "sol.txt").read_text(encoding="utf-8").strip()
                engine.run(image, policy["build"], [], "/work", None, user="10000:10000")
                work_env = dict(engine.run_calls[-1]["env"])
                engine.run(image, policy["score"], [], "/output", {"OPENRSI_BROKER": "1"}, user="20001:20001")
                output_env = dict(engine.run_calls[-1]["env"])
                scored_calls.append({"text": text, "work_env": work_env, "output_env": output_env})
                return {"status": "evaluated", "score": 777 if text == "selected-v2" else 999}

            with patch.object(author, "docker", side_effect=fake_docker), patch.object(checks, "score", side_effect=fake_score):
                harness_res = run_package(spec, phase="harness")
                self.assertEqual(harness_res["phase"], "harness")
                self.assertEqual(len(scored_calls), 0)
                self.assertFalse((output_dir / "result.json").exists())
                self.assertTrue((output_dir / "harness-phase.json").is_file())
                self.assertIsNone(harness_res["workspace_candidate_digest"])
                self.assertFalse((output_dir / "candidate").exists())
                self.assertTrue((output_dir / "logs/001-harness.log").is_file())

                # When require_explicit_selection=True and no selection.json exists, final-score marks invalid
                # and keeps output/candidate absent so verifier digest parity holds.
                missing_res = run_package(spec, phase="final-score")
                self.assertEqual(missing_res["selection_source"], "missing_required_selection")
                self.assertEqual(missing_res["evaluation"]["reason"], "explicit_final_selection_missing")
                self.assertIsNone(missing_res["candidate_digest"])
                self.assertFalse((output_dir / "candidate").exists())
                self.assertEqual(len(scored_calls), 0)

                # Even if a stale output/candidate directory somehow existed, missing_required_selection clears it.
                stale_cand = output_dir / "candidate"
                stale_cand.mkdir()
                (stale_cand / "stale.txt").write_text("stale\n", encoding="utf-8")
                missing_res_2 = run_package(spec, phase="final-score")
                self.assertIsNone(missing_res_2["candidate_digest"])
                self.assertFalse((output_dir / "candidate").exists())

                # Write frozen selection.json handoff and retained candidate, then re-run final-score.
                sel_src = root / "selected-src"
                sel_src.mkdir()
                (sel_src / "sol.txt").write_text("selected-v2\n", encoding="utf-8")
                retained_sel = build_retained_candidate(sel_src, "submission")
                sel_sha = retained_sel["candidate_sha256"]
                passing_dir = output_dir / "usage/passing-candidates"
                passing_dir.mkdir(parents=True, exist_ok=True)
                (passing_dir / f"{sel_sha}.json").write_text(json.dumps(retained_sel), encoding="utf-8")
                sel_dir = output_dir / "usage/final-submission"
                sel_dir.mkdir(parents=True, exist_ok=True)
                (sel_dir / "selection.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "run_id": spec["run_id"],
                        "candidate_sha256": sel_sha,
                        "finalize": True,
                        "digest_format": PACKAGE_DIGEST_FORMAT,
                    }),
                    encoding="utf-8",
                )

                # Wrong run_id in selection.json must be rejected.
                with self.assertRaisesRegex(ValueError, "run_id"):
                    _read_frozen_selection(output_dir / "usage", "wrong-run-id")

                spec_path = root / "spec.json"
                spec_path.write_text(json.dumps(spec), encoding="utf-8")
                rc = run_package_main([str(spec_path), "--phase", "final-score"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(scored_calls), 1)
                self.assertEqual(scored_calls[0]["text"], "selected-v2")
                self.assertNotIn("FINAL_TEST_SEED", scored_calls[0]["work_env"])
                self.assertEqual(scored_calls[0]["output_env"]["FINAL_TEST_SEED"], "final-seed-42")
                result_doc = json.loads((output_dir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result_doc["evaluation"]["score"], 777)
                self.assertEqual(result_doc["candidate_digest"], sel_sha)
                self.assertEqual(result_doc["selection_source"], "explicit_selection")
                # Phase 2 must preserve Phase 1's 001-harness.log and increment log prefixes cleanly.
                self.assertTrue((output_dir / "logs/001-harness.log").is_file())
                self.assertTrue((output_dir / "logs/002-candidate.log").is_file())
                self.assertTrue((output_dir / "logs/003-scorer.log").is_file())

                # CLI --validate-only --skip-image-check --phase final-score
                proc = subprocess.run(
                    [sys.executable, str(REPO / "dungeness"), "run-package", str(spec_path),
                     "--validate-only", "--skip-image-check", "--phase", "final-score"],
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(json.loads(proc.stdout)["phase"], "final-score")

    def test_final_score_engine_reuses_existing_logs_without_file_exists_error_and_rejects_symlink(self) -> None:
        class RealLikeDockerChecks:
            def __init__(self, author, env, output):
                self.author, self.env, self.output = author, env, output
                self.tags, self.log_count = [], 0
                self.dependencies = None
                self.scratch_image = None
                self.verify_scope = os.environ.get("OPENRSI_VERIFY_IMAGE_SCOPE")
                self.seconds = env["limits"]["harness"]["timeout_seconds"]
                self.logs = output / "logs"
                self.logs.mkdir()

            def log(self, label, text, *, fallback=False):
                self.log_count += 1
                (self.logs / f"{self.log_count:03d}-{label}.log").write_text(text, encoding="utf-8")

        class FakeChecksModule:
            DockerChecks = RealLikeDockerChecks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {"limits": {"harness": {"timeout_seconds": 60}}}

            # Existing logs dir from Phase 1 must not raise FileExistsError and must advance log_count.
            out_dir = root / "output"
            logs_dir = out_dir / "logs"
            logs_dir.mkdir(parents=True)
            (logs_dir / "001-harness.log").write_text("phase-1\n", encoding="utf-8")
            (logs_dir / "004-cleanup.log").write_text("phase-1-cleanup\n", encoding="utf-8")

            engine = make_final_score_engine(
                FakeChecksModule, None, env, out_dir,
                final_scorer_env={"SEED": "1"}, deadline_seconds=30,
            )
            self.assertEqual(engine.output, out_dir)
            self.assertEqual(engine.logs, logs_dir)
            self.assertEqual(engine.seconds, 60)
            self.assertEqual(engine.tags, [])
            self.assertIsNone(engine.dependencies)
            self.assertIsNone(engine.scratch_image)
            self.assertEqual(engine.log_count, 4)

            engine.log("candidate", "phase-2\n")
            self.assertEqual((logs_dir / "001-harness.log").read_text(encoding="utf-8"), "phase-1\n")
            self.assertEqual((logs_dir / "005-candidate.log").read_text(encoding="utf-8"), "phase-2\n")

            # Symlinked output/logs must fail closed.
            sym_out = root / "sym-output"
            sym_out.mkdir()
            (sym_out / "logs").symlink_to(logs_dir)
            with self.assertRaisesRegex(ValueError, "Output logs path cannot be a symlink"):
                make_final_score_engine(
                    FakeChecksModule, None, env, sym_out,
                    final_scorer_env={}, deadline_seconds=30,
                )

    def test_final_score_fail_closed_prior_state_accounting_and_workspace_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)
            prob_dir = root / "problem"
            source_sha = _make_fake_problem(prob_dir)
            harness_dir = root / "harness"
            harness_dir.mkdir()
            (harness_dir / "harness.json").write_text(
                json.dumps({"kind": "harness", "execution": {"entrypoint": ["python", "/run.py"]}}),
                encoding="utf-8",
            )
            author, checks, _ = load_verified_tools(tools_dir, tools_sha)

            def fake_docker(*args, timeout=60):
                if args[:2] == ("image", "inspect"):
                    return json.dumps([{"Id": args[2], "Os": "linux", "Architecture": "arm64", "Config": {}}])
                if args[:1] == ("inspect",):
                    return json.dumps({"Running": False, "Error": "", "ExitCode": 0})
                return ""

            def make_phase1_output(name: str, *, require_explicit: bool = False) -> tuple[dict, Path]:
                out = root / name
                spec = _base_spec(
                    source=prob_dir, source_sha=source_sha, tools=tools_dir,
                    tools_sha=tools_sha, harness_dir=harness_dir, output=out,
                )
                spec["interactive_evaluation"] = {
                    "enabled": False, "mode": "dev", "require_explicit_selection": require_explicit,
                }
                with patch.object(author, "docker", side_effect=fake_docker):
                    run_package(spec, phase="harness")
                return spec, out

            # 1. Missing and symlinked usage/summary.json must fail closed (never fabricate settled $0).
            spec_missing, out_missing = make_phase1_output("out-missing-summary")
            summary_path = out_missing / "usage/summary.json"
            saved_summary = summary_path.read_text(encoding="utf-8")
            summary_path.unlink()
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(ValueError, "summary\\.json"):
                    run_package(spec_missing, phase="final-score")

            outside_summary = root / "outside-summary.json"
            outside_summary.write_text(saved_summary, encoding="utf-8")
            summary_path.symlink_to(outside_summary)
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(ValueError, "summary\\.json"):
                    run_package(spec_missing, phase="final-score")
            summary_path.unlink()

            # Non-settled or null model_accounting_state must fail closed.
            bad_acct = json.loads(saved_summary)
            bad_acct["usage"]["model_accounting_state"] = None
            summary_path.write_text(json.dumps(bad_acct), encoding="utf-8")
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(RuntimeError, "accounting is incomplete"):
                    run_package(spec_missing, phase="final-score")

            # 2. Wrong or null run_id in summary.json, harness-phase.json, harness.json, and selection.json.
            spec_runid, out_runid = make_phase1_output("out-runid")
            orig_summary = json.loads((out_runid / "usage/summary.json").read_text(encoding="utf-8"))
            for bad_id in ("other-run", None):
                tampered = json.loads(json.dumps(orig_summary))
                tampered["run_id"] = bad_id
                (out_runid / "usage/summary.json").write_text(json.dumps(tampered), encoding="utf-8")
                with patch.object(author, "docker", side_effect=fake_docker):
                    with self.assertRaisesRegex(ValueError, "summary\\.json run_id"):
                        run_package(spec_runid, phase="final-score")
            (out_runid / "usage/summary.json").write_text(json.dumps(orig_summary), encoding="utf-8")

            orig_hp = json.loads((out_runid / "harness-phase.json").read_text(encoding="utf-8"))
            for bad_id in ("other-run", None):
                tampered = json.loads(json.dumps(orig_hp))
                tampered["run_id"] = bad_id
                (out_runid / "harness-phase.json").write_text(json.dumps(tampered), encoding="utf-8")
                with patch.object(author, "docker", side_effect=fake_docker):
                    with self.assertRaisesRegex(ValueError, "harness-phase\\.json run_id"):
                        run_package(spec_runid, phase="final-score")
            (out_runid / "harness-phase.json").write_text(json.dumps(orig_hp), encoding="utf-8")

            orig_hm = json.loads((out_runid / "harness.json").read_text(encoding="utf-8"))
            for bad_id in ("other-run", None):
                tampered = json.loads(json.dumps(orig_hm))
                tampered["run_id"] = bad_id
                (out_runid / "harness.json").write_text(json.dumps(tampered), encoding="utf-8")
                with patch.object(author, "docker", side_effect=fake_docker):
                    with self.assertRaisesRegex(ValueError, "harness\\.json run_id"):
                        run_package(spec_runid, phase="final-score")
            bad_hm_types = json.loads(json.dumps(orig_hm))
            bad_hm_types["exit_code"] = True
            (out_runid / "harness.json").write_text(json.dumps(bad_hm_types), encoding="utf-8")
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(ValueError, "exit_code"):
                    run_package(spec_runid, phase="final-score")
            (out_runid / "harness.json").write_text(json.dumps(orig_hm), encoding="utf-8")

            sel_dir = out_runid / "usage/final-submission"
            sel_dir.mkdir(parents=True, exist_ok=True)
            for bad_sel in (
                {"schema_version": 1, "run_id": None, "candidate_sha256": "a" * 64, "finalize": True},
                {"schema_version": 1, "candidate_sha256": "a" * 64, "finalize": True},
                {"schema_version": 1, "run_id": "other-run", "candidate_sha256": "a" * 64, "finalize": True},
            ):
                (sel_dir / "selection.json").write_text(json.dumps(bad_sel), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "run_id"):
                    _read_frozen_selection(out_runid / "usage", spec_runid["run_id"])
            (sel_dir / "selection.json").unlink()

            # 3. Deleted output/candidate/ when harness-phase.json recorded a workspace_candidate_digest fails closed.
            spec_del, out_del = make_phase1_output("out-deleted-cand")
            self.assertIsNotNone(
                json.loads((out_del / "harness-phase.json").read_text(encoding="utf-8"))["workspace_candidate_digest"]
            )
            for p in (out_del / "candidate").rglob("*"):
                p.chmod(0o700 if p.is_dir() else 0o600)
            import shutil
            shutil.rmtree(out_del / "candidate")
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(ValueError, "missing before final scoring"):
                    run_package(spec_del, phase="final-score")

            # 4. Unexpected injected output/candidate/ when workspace_candidate_digest is None fails closed.
            spec_inj, out_inj = make_phase1_output("out-injected-cand")
            hp_inj = json.loads((out_inj / "harness-phase.json").read_text(encoding="utf-8"))
            hp_inj["workspace_candidate_digest"] = None
            (out_inj / "harness-phase.json").write_text(json.dumps(hp_inj), encoding="utf-8")
            with patch.object(author, "docker", side_effect=fake_docker):
                with self.assertRaisesRegex(ValueError, "Unexpected output/candidate"):
                    run_package(spec_inj, phase="final-score")

            # Removing the unexpected dir yields clean invalid workspace_fallback with candidate_digest=None.
            for p in (out_inj / "candidate").rglob("*"):
                p.chmod(0o700 if p.is_dir() else 0o600)
            shutil.rmtree(out_inj / "candidate")
            with patch.object(author, "docker", side_effect=fake_docker):
                res_none = run_package(spec_inj, phase="final-score")
            self.assertEqual(res_none["evaluation"]["status"], "invalid")
            self.assertIsNone(res_none["candidate_digest"])
            self.assertFalse((out_inj / "candidate").exists())

    def test_replace_candidate_snapshot_rejects_internal_symlinks_before_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            outside = root / "outside.txt"
            outside.write_text("immutable\n", encoding="utf-8")
            outside.chmod(0o444)

            src = root / "src"
            src.mkdir()
            (src / "sol.txt").write_text("new\n", encoding="utf-8")

            dst = root / "candidate"
            dst.mkdir()
            (dst / "link.txt").symlink_to(outside)

            with self.assertRaisesRegex(ValueError, "symlink"):
                _replace_candidate_snapshot(src, dst)
            # Symlink target permissions outside candidate/ must never have been altered.
            self.assertEqual(outside.stat().st_mode & 0o777, 0o444)


class RetentionSizeCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_nine_mib_multifile_candidate_compat_in_score_mode_and_400_in_strict_modes(self) -> None:
        import time
        import test_gateway  # noqa: F401
        import gateway
        from gateway_runtime import Gateway

        part_a = b"a" * (4_600_000)
        part_b = b"b" * (4_600_000)
        self.assertGreater(len(part_a) + len(part_b), MAX_RETAINED_CANDIDATE_BYTES)
        tar_9mib = _make_tar([("part_a.txt", part_a), ("part_b.txt", part_b)])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "tools"
            tools_sha = _make_fake_tools(tools_dir)
            author, checks, _ = load_verified_tools(tools_dir, tools_sha)
            policy = {"candidate_path": "submission", "build": ["python", "/b.py"], "score": ["python", "/s.py"]}
            env = {"score": {"name": "latency", "direction": "minimize"}, "limits": {}}

            def run_dispatcher_once(mode: str, strict_retention: bool) -> tuple[dict, int]:
                score_calls = 0
                real_score = checks.score

                def counting_score(*args, **kwargs):
                    nonlocal score_calls
                    score_calls += 1
                    return real_score(*args, **kwargs)

                run_root = root / f"run-{mode}-{strict_retention}"
                channel = run_root / "channel"
                registry: set[str] = set()
                lock = threading.Lock()
                backend = make_eval_backend(
                    mode,
                    author=author,
                    checks=checks,
                    evaluator_image=IMG_A,
                    evaluator_policy=policy,
                    env=env,
                    container_registry=registry,
                    registry_lock=lock,
                    strict_retention=strict_retention,
                )
                dispatcher = HostEvalDispatcher(
                    author=author,
                    checks=checks,
                    backend=backend,
                    relative="submission",
                    channel_dir=channel,
                    scratch_root=run_root / "scratch",
                    max_parallel=1,
                    max_source_bytes=32 * 1024 * 1024,
                    container_registry=registry,
                    registry_lock=lock,
                    strict_retention=strict_retention,
                )
                dispatcher.start()
                try:
                    with patch.object(checks, "score", side_effect=counting_score):
                        req_id = "a" * 32
                        (channel / "requests" / f"{req_id}.body").write_bytes(tar_9mib)
                        atomic_write_json(
                            channel / "requests" / f"{req_id}.json",
                            {"req_id": req_id, "content_type": "application/x-tar"},
                        )
                        resp_path = channel / "responses" / f"{req_id}.json"
                        deadline = time.monotonic() + 10.0
                        while not resp_path.exists():
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.02)
                        return json.loads(resp_path.read_text(encoding="utf-8")), score_calls
                finally:
                    dispatcher.shutdown()

            # (a) Existing mode="score" with require_explicit_selection=False (strict_retention=False):
            # 9 MiB passing candidate succeeds with HTTP 200 and retained_candidate=None (and gateway accepts it).
            resp_compat, calls_compat = run_dispatcher_once("score", strict_retention=False)
            self.assertEqual(resp_compat["status_code"], 200)
            self.assertEqual(calls_compat, 1)
            self.assertEqual(resp_compat["body"]["status"], "ok")
            self.assertEqual(resp_compat["body"]["score"], 42)
            self.assertIsNone(resp_compat["body"]["retained_candidate"])

            usage_dir = root / "usage-compat"
            usage_dir.mkdir(mode=0o700)
            with patch.dict(
                os.environ,
                {
                    "TESTBED_RUN_ID": "compat-9mib-run",
                    "TESTBED_USAGE_DIR": str(usage_dir),
                    "DUNGENESS_EVALUATOR_PORT": "8090",
                    "DUNGENESS_MAX_SUBMISSIONS": "3",
                    "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": str(32 * 1024 * 1024),
                    "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "1",
                },
            ):
                runtime = Gateway()
                await runtime.evaluator.aclose()
                runtime.evaluator.client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=resp_compat["body"])),
                    follow_redirects=False,
                )
                try:
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=gateway.app), base_url="http://gateway"
                        ) as client:
                            gw_resp = await client.post(
                                "/evaluator/score",
                                content=tar_9mib,
                                headers={"content-type": "application/x-tar"},
                            )
                            self.assertEqual(gw_resp.status_code, 200, gw_resp.text)
                            self.assertEqual(gw_resp.json()["score"], 42)
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()

            # (b) Strict retention (mode="dev" OR mode="score" + require_explicit_selection=True):
            # rejected BEFORE checks.score() with HTTP 400 (zero scoring calls, no 502, gateway refunds submission).
            for mode in ("dev", "score"):
                resp_strict, calls_strict = run_dispatcher_once(mode, strict_retention=True)
                self.assertEqual(resp_strict["status_code"], 400)
                self.assertEqual(calls_strict, 0)
                self.assertIn("limit", resp_strict["body"]["error"].lower())

                usage_strict = root / f"usage-strict-{mode}"
                usage_strict.mkdir(mode=0o700)
                with patch.dict(
                    os.environ,
                    {
                        "TESTBED_RUN_ID": f"strict-9mib-{mode}",
                        "TESTBED_USAGE_DIR": str(usage_strict),
                        "DUNGENESS_EVALUATOR_PORT": "8090",
                        "DUNGENESS_MAX_SUBMISSIONS": "3",
                        "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": str(32 * 1024 * 1024),
                        "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "0",
                    },
                ):
                    runtime = Gateway()
                    await runtime.evaluator.aclose()
                    runtime.evaluator.client = httpx.AsyncClient(
                        transport=httpx.MockTransport(lambda _req, body=resp_strict["body"]: httpx.Response(400, json=body)),
                        follow_redirects=False,
                    )
                    try:
                        with patch.object(gateway, "gateway", runtime):
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=gateway.app), base_url="http://gateway"
                            ) as client:
                                gw_resp = await client.post(
                                    "/evaluator/score",
                                    content=tar_9mib,
                                    headers={"content-type": "application/x-tar"},
                                )
                                self.assertEqual(gw_resp.status_code, 400)
                                status_resp = await client.get("/evaluator/status")
                                self.assertEqual(status_resp.json()["submissions_used"], 0)
                    finally:
                        await runtime.evaluator.aclose()
                        await runtime.client.aclose()


class SelectFinalHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_final_stopping_idempotency_and_corrupt_selection_fail_closed(self) -> None:
        import asyncio
        import test_gateway  # noqa: F401
        import gateway
        import gateway_evaluator
        from gateway_runtime import Gateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            usage_dir = root / "usage"
            usage_dir.mkdir(mode=0o700)

            cand1_dir = root / "c1"
            cand1_dir.mkdir()
            (cand1_dir / "sol.txt").write_text("10\n", encoding="utf-8")
            retained_1 = build_retained_candidate(cand1_dir, "submission")
            sha_1 = retained_1["candidate_sha256"]

            passing_dir = usage_dir / "passing-candidates"
            passing_dir.mkdir(mode=0o700)
            (passing_dir / f"{sha_1}.json").write_text(json.dumps(retained_1), encoding="utf-8")

            with patch.dict(
                os.environ,
                {
                    "TESTBED_RUN_ID": "select-hardening-run",
                    "TESTBED_USAGE_DIR": str(usage_dir),
                    "DUNGENESS_EVALUATOR_PORT": "8090",
                    "DUNGENESS_MAX_SUBMISSIONS": "5",
                    "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "0",
                },
            ):
                runtime = Gateway()
                await runtime.evaluator.aclose()
                runtime.evaluator.client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})),
                    follow_redirects=False,
                )
                try:
                    with patch.object(gateway, "gateway", runtime):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=gateway.app), base_url="http://gateway"
                        ) as client:
                            # Initial non-final selection writes selection.json and logs 1 event.
                            r1 = await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": False})
                            self.assertEqual(r1.status_code, 200)

                            # Repeated idempotent (sha_1, finalize=False) short-circuits BEFORE verify_retained_candidate
                            # and does NOT emit duplicate audit events.
                            with patch.object(gateway_evaluator, "verify_retained_candidate", side_effect=AssertionError("should not re-verify")):
                                r2 = await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": False})
                                self.assertEqual(r2.status_code, 200)
                                self.assertFalse(r2.json()["finalize"])

                            # Upgrading (sha_1, False) -> (sha_1, True) verifies and locks.
                            r3 = await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})
                            self.assertEqual(r3.status_code, 200)
                            self.assertTrue(r3.json()["finalize"])

                            # Attempting to unlock or change after finalize=True fails with 409 BEFORE verify_retained_candidate.
                            with patch.object(gateway_evaluator, "verify_retained_candidate", side_effect=AssertionError("should not re-verify")):
                                r4 = await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": False})
                                self.assertEqual(r4.status_code, 409)
                                r5 = await client.post("/evaluator/select-final", json={"candidate_sha256": "b" * 64, "finalize": True})
                                self.assertEqual(r5.status_code, 409)
                                # Idempotent finalized call returns 200 immediately without re-verifying.
                                r6 = await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})
                                self.assertEqual(r6.status_code, 200)

                            # Corrupt, oversized, or wrong-run_id selection.json fails closed with 409 BEFORE verify_retained_candidate.
                            sel_path = usage_dir / "final-submission/selection.json"
                            with patch.object(gateway_evaluator, "verify_retained_candidate", side_effect=AssertionError("should not re-verify")):
                                sel_path.write_text("{not-json", encoding="utf-8")
                                self.assertEqual(
                                    (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})).status_code,
                                    409,
                                )
                                sel_path.write_text("x" * (gateway_evaluator.MAX_SELECT_FINAL_BYTES + 10), encoding="utf-8")
                                self.assertEqual(
                                    (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})).status_code,
                                    409,
                                )
                                sel_path.write_text(
                                    json.dumps({"schema_version": 1, "run_id": "wrong-run", "candidate_sha256": sha_1, "finalize": False}),
                                    encoding="utf-8",
                                )
                                self.assertEqual(
                                    (await client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})).status_code,
                                    409,
                                )
                            sel_path.unlink()

                            # Re-check gateway.stopping INSIDE _select_lock.
                            await runtime.evaluator._select_lock.acquire()
                            task = asyncio.create_task(
                                client.post("/evaluator/select-final", json={"candidate_sha256": sha_1, "finalize": True})
                            )
                            await asyncio.sleep(0.05)
                            runtime.stopping = True
                            runtime.evaluator._select_lock.release()
                            r_stop = await task
                            self.assertEqual(r_stop.status_code, 503)
                            self.assertFalse(sel_path.exists())
                finally:
                    await runtime.evaluator.aclose()
                    await runtime.client.aclose()

            events = [
                json.loads(line)
                for line in (usage_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            select_events = [e for e in events if e.get("kind") == "evaluation.final_selected"]
            self.assertEqual(len(select_events), 2)
            self.assertEqual([(e["data"]["candidate_sha256"], e["data"]["finalize"]) for e in select_events], [(sha_1, False), (sha_1, True)])


if __name__ == "__main__":
    unittest.main()
