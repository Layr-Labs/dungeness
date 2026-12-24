"""Unit tests for the unified openrsi-problem-v1 package runner (Step 1)."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from dungeness.package.candidates import (
    candidate_files,
    capture_candidate,
    digest_files,
    safe_relative,
)
from dungeness.package.runner import (
    build_gateway_environment,
    hardened_container_args,
    load_verified_source,
    load_verified_tools,
    make_final_score_engine,
    run_package,
    tools_digest,
    validate_host_capacity,
    validate_interactive_policy,
    validate_package_spec,
)

IMG_A = "sha256:" + "a" * 64
IMG_B = "sha256:" + "b" * 64
IMG_C = "sha256:" + "c" * 64
HEX_ZERO = "0" * 64


def _make_fake_tools(root: Path) -> str:
    """Create a minimal synthetic openrsi-problems toolset and return its tools_sha256."""
    (root / "script").mkdir(parents=True)
    (root / "tools/problem-publisher/shared").mkdir(parents=True)
    (root / "tools/problem-publisher/publisher").mkdir(parents=True)

    (root / "script/problem.py").write_text(
        """
from pathlib import Path
import hashlib, json, re

IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\\Z")

class CheckError(ValueError):
    pass

def json_read(path, limit=65536):
    return json.loads(Path(path).read_text(encoding="utf-8"))

def write_json(path, value):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value, indent=2, sort_keys=True) + "\\n", encoding="utf-8")

def relative(value):
    if not isinstance(value, str) or not value or value.startswith("/") or ".." in value.split("/"):
        raise CheckError(f"bad relative: {value!r}")
    return Path(value)

def command_args(value):
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise CheckError("bad command args")

def source_files(folder):
    folder = Path(folder)
    out = {}
    for p in sorted(folder.rglob("*")):
        if p.is_symlink():
            raise CheckError("symlink")
        if p.is_file():
            rel = p.relative_to(folder).as_posix()
            out[rel] = (p.read_bytes(), bool(p.stat().st_mode & 0o111))
    return out

def digest(files):
    inv = [{"path": k, "sha256": hashlib.sha256(v[0]).hexdigest(), "executable": v[1]} for k, v in sorted(files.items())]
    return hashlib.sha256(json.dumps(inv, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def copy_files(files, target):
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    for k, (raw, exe) in files.items():
        p = target / k
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        p.chmod(0o755 if exe else 0o644)

def validate_constraints(folder):
    return None

def validate_presentation(folder):
    return None

def validate(folder):
    files = source_files(folder)
    definition = json_read(Path(folder) / "definition.json")
    checks = json_read(Path(folder) / "checks.json")
    return definition, checks, files

def writable(path):
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p

def docker(*args, timeout=60):
    raise RuntimeError("unpatched docker")

def run_command(argv, timeout=60, *, log_path=None):
    raise RuntimeError("unpatched run_command")
""",
        encoding="utf-8",
    )

    (root / "script/check_contract.py").write_text(
        """
import json
from pathlib import Path

def environment(source, author):
    return json.loads((Path(source) / "environment.json").read_text(encoding="utf-8"))

def compatibility(env, runtime):
    issues = []
    if runtime.get("cpus", 0) < env["limits"]["scorer"]["cpus"]:
        issues.append("scorer cpus exceed host")
    if runtime.get("memory_mib", 0) < env["limits"]["scorer"]["memory_mib"]:
        issues.append("scorer memory exceeds host")
    return issues

def per_slot_evaluator(limits, protected_stages):
    if protected_stages:
        mem = limits["scorer"]["memory_mib"] + max(s["limits"]["memory_mib"] for s in protected_stages.values())
        cpus = limits["scorer"]["cpus"] + max(s["limits"]["cpus"] for s in protected_stages.values())
    else:
        mem = max(limits["candidate"]["memory_mib"], limits["scorer"]["memory_mib"])
        cpus = max(limits["candidate"]["cpus"], limits["scorer"]["cpus"])
    return {"shared": False, "memory_mib": mem, "cpus": cpus}
""",
        encoding="utf-8",
    )

    (root / "script/problem_check.py").write_text(
        """
from contextlib import contextmanager
import tempfile
from pathlib import Path

class DockerChecks:
    def __init__(self, author, env, output):
        self.author = author
        self.env = env
        self.output = Path(output)
        self.tags = []
        self.log_count = 0
        self.dependencies = None
        self.scratch_image = None
        self.logs = self.output / "logs"
        self.logs.mkdir()
        self.created = []
        self.commands = []
        self.run_calls = []
        self.closed = False

    def log(self, label, output, *, fallback=False):
        self.log_count += 1
        (self.logs / f"{self.log_count:03d}-{label}.log").write_text(output, encoding="utf-8")

    def create(self, image, argv, mounts, workdir, limit, env=None, user="10000:10000", interactive=False, network="none"):
        self.created.append({
            "image": image, "argv": argv, "mounts": mounts, "workdir": workdir,
            "limit": dict(limit), "env": dict(env or {}), "user": user, "network": network,
        })
        return "fake-harness-container"

    def command(self, label, args, timeout):
        self.log_count += 1
        (self.logs / f"{self.log_count:03d}-{label}.log").write_text("ok\\n", encoding="utf-8")
        self.commands.append({"label": label, "args": list(args), "timeout": timeout})
        return 0, "ok"

    def run(self, image, argv, mounts, workdir, env=None, user="10000:10000"):
        stage = {"/work": "candidate", "/output": "scorer"}.get(workdir, "harness")
        self.log(stage, "ok\\n")
        self.run_calls.append({"workdir": workdir, "env": dict(env or {}), "user": user, "argv": list(argv)})
        return 0, "ok"

    def close(self):
        self.closed = True

@contextmanager
def docker_scratch(prefix, get_engine, *, dir=None):
    with tempfile.TemporaryDirectory(prefix=prefix, dir=dir) as tmp:
        yield Path(tmp)

def docker_runtime(author, env, output):
    return {
        "backend": "docker", "os": "linux", "architecture": env["requirements"]["architecture"],
        "daemon_architecture": env["requirements"]["architecture"], "execution_mode": "native",
        "engine_version": "27.0.0", "capabilities": ["offline-v1"],
        "memory_mib": 32768, "cpus": 8, "local_free_disk_mib": 100000,
    }

def score(author, engine, image, policy, candidate, stage, env):
    engine.run(image, policy["build"], [], "/work", None, user="10000:10000")
    engine.run(image, policy["score"], [], "/output", {"OPENRSI_BROKER": "1"}, user="20001:20001")
    return {"status": "evaluated", "score": 42, "metrics": {"latency_ns": 42}}
""",
        encoding="utf-8",
    )
    (root / "tools/problem-publisher/shared/openrsi_contract.py").write_text("# stub\n", encoding="utf-8")
    (root / "tools/problem-publisher/publisher/publish.py").write_text("# stub\n", encoding="utf-8")
    return tools_digest(root)


def _make_fake_problem(
    root: Path,
    *,
    include_checks: bool = True,
    with_research: bool = False,
    scorer_timeout: int = 12000,
    candidate_timeout: int = 60,
) -> str:
    (root / "content/problem").mkdir(parents=True)
    (root / "content/workspace/submission").mkdir(parents=True)
    (root / "content/problem/description.md").write_text("# Problem\n", encoding="utf-8")
    (root / "content/workspace/submission/sol.txt").write_text("seed\n", encoding="utf-8")
    evaluator: dict[str, object] = {
        "candidate_path": "submission",
        "build": ["python", "/opt/problem/build.py"],
        "score": ["python", "/opt/problem/score.py"],
    }
    if with_research:
        evaluator["research"] = ["python", "/opt/problem/research.py"]
    (root / "definition.json").write_text(
        json.dumps(
            {
                "id": "demo-problem",
                "release": "draft-v1",
                "title": "Demo",
                "description": "Demo problem",
                "evaluator": evaluator,
            }
        ),
        encoding="utf-8",
    )
    (root / "environment.json").write_text(
        json.dumps(
            {
                "version": 1,
                "requirements": {"os": "linux", "architecture": ["arm64", "amd64"], "capabilities": ["offline-v1"]},
                "limits": {
                    "harness": {"cpus": 1, "memory_mib": 512, "timeout_seconds": 60},
                    "candidate": {"cpus": 1, "memory_mib": 512, "timeout_seconds": candidate_timeout},
                    "scorer": {"cpus": 1, "memory_mib": 2048, "timeout_seconds": scorer_timeout},
                },
                "score": {"name": "latency", "unit": "ns", "kind": "integer", "direction": "minimize"},
                "verification_gaps": [],
            }
        ),
        encoding="utf-8",
    )
    if include_checks:
        (root / "checks.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            files[p.relative_to(root).as_posix()] = (p.read_bytes(), bool(p.stat().st_mode & 0o111))
    inv = [
        {"path": k, "sha256": hashlib.sha256(v[0]).hexdigest(), "executable": v[1]}
        for k, v in sorted(files.items())
    ]
    return hashlib.sha256(json.dumps(inv, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _base_spec(
    *,
    source: Path,
    source_sha: str,
    tools: Path,
    tools_sha: str,
    harness_dir: Path,
    output: Path,
) -> dict:
    return {
        "schema_version": 1,
        "run_id": "local-test-001",
        "package": {
            "source": str(source),
            "tools": str(tools),
            "source_sha256": source_sha,
            "tools_sha256": tools_sha,
            "evaluator_image": IMG_A,
            "gateway_image": IMG_B,
            "architecture": "arm64",
        },
        "harness": {
            "source_dir": str(harness_dir),
            "image": IMG_C,
        },
        "resources": {
            "workspace": {"cpus": 2, "memory_mib": 2048, "storage_mib": 10240},
            "evaluator_slot": {"cpus": 4, "memory_mib": 12288},
            "system_overhead_mib": 2048,
        },
        "limits": {
            "max_seconds": 3600,
            "max_model_credits": 0,
            "max_model_tokens": None,
            "final_evaluation_timeout_seconds": 12060,
        },
        "interactive_evaluation": {"enabled": False},
        "model_access": {"mode": "offline"},
        "final_scorer_env": {},
        "output": str(output),
    }


class CandidateCaptureTests(unittest.TestCase):
    def test_safe_relative_and_capture_rejects_symlinks_and_collisions(self) -> None:
        self.assertEqual(safe_relative("submission/a.lean"), "submission/a.lean")
        for bad in ("", "/abs", "../up", "a/../b", "a\\b", "a,b", "a\x00b"):
            with self.assertRaises(ValueError):
                safe_relative(bad)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cand = root / "submission"
            cand.mkdir()
            (cand / "Main.lean").write_text("theorem t : True := trivial\n", encoding="utf-8")
            out = root / "frozen"
            files, digest = capture_candidate(cand, out, "submission")
            self.assertEqual(digest, digest_files(files))
            # Must match openrsi-package-files-sha256-v1 ({path: sha256} dict canonical JSON).
            expected_dict_digest = hashlib.sha256(
                json.dumps(
                    {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            self.assertEqual(digest, expected_dict_digest)
            self.assertTrue((out / "Main.lean").is_file())

            # Symlink inside candidate must be rejected via O_NOFOLLOW.
            (cand / "link.lean").symlink_to(cand / "Main.lean")
            with self.assertRaisesRegex(ValueError, "symlink"):
                candidate_files(cand, "submission")

    def test_capture_rejects_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cand = root / "submission"
            cand.mkdir()
            (cand / "big.bin").write_bytes(b"x" * 200)
            with self.assertRaisesRegex(ValueError, "limit"):
                candidate_files(cand, "submission", max_bytes=100)


class PackageRunnerContractTests(unittest.TestCase):
    def test_runtime_clients_bypass_inherited_build_proxy(self) -> None:
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(503 if self.path.startswith("http:") else 200)
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            address = f"http://127.0.0.1:{server.server_port}"
            # Model Docker's automatic proxy injection. urllib would send even
            # loopback health checks through the build proxy without overrides.
            inherited = {**os.environ, **{name: address for name in
                         ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")},
                         "NO_PROXY": "", "no_proxy": ""}
            probe = f"import urllib.request; urllib.request.urlopen('{address}/healthz', timeout=2)"
            before = subprocess.run([sys.executable, "-c", probe], env=inherited, capture_output=True, timeout=5)
            self.assertNotEqual(before.returncode, 0)
            self.assertEqual(requests, [address + "/healthz"])
            for role in ("gateway", "eval-bridge", "harness"):
                with self.subTest(role=role):
                    supplied = {"DUNGENESS_MODEL_HTTPS_PROXY": "http://model-proxy:3129"}
                    args = hardened_container_args(
                        role, "amd64", "internal", memory="1g", cpus="1", tmp_size="64m",
                        workdir="/tmp", mounts=[], env_vars=supplied,
                    )
                    overrides = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--env")
                    after = subprocess.run([sys.executable, "-c", probe], env={**inherited, **overrides},
                                           capture_output=True, timeout=5)
                    self.assertEqual(after.returncode, 0, after.stderr.decode())
                    self.assertEqual(requests[-1], "/healthz")
                    self.assertEqual(overrides["DUNGENESS_MODEL_HTTPS_PROXY"], supplied["DUNGENESS_MODEL_HTTPS_PROXY"])
                    self.assertEqual(len(supplied), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_runtime_contract_declares_package_runner_v1(self) -> None:
        contract = json.loads((REPO / "runtime-contract.json").read_text(encoding="utf-8"))
        self.assertIn("package-runner-v1", contract["capabilities"])

    def test_spec_validation_preserves_limits_without_clamping_and_enforces_rule_6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            spec = _base_spec(
                source=root / "prob",
                source_sha=HEX_ZERO,
                tools=root / "tools",
                tools_sha=HEX_ZERO,
                harness_dir=root / "harness",
                output=root / "out",
            )
            validated = validate_package_spec(spec)
            self.assertEqual(validated["resources"]["workspace"]["cpus"], 2)
            self.assertEqual(validated["resources"]["evaluator_slot"]["memory_mib"], 12288)
            self.assertEqual(validated["limits"]["final_evaluation_timeout_seconds"], 12060)
            self.assertFalse(validated["interactive_evaluation"]["enabled"])

            # Rule 6: interactive + non-empty final_scorer_env MUST fail closed.
            bad_secret = json.loads(json.dumps(spec))
            bad_secret["interactive_evaluation"]["enabled"] = True
            bad_secret["final_scorer_env"] = {"CONSENSUS_SEED_KEY": "held-out-secret"}
            with self.assertRaisesRegex(ValueError, "final_scorer_env"):
                validate_package_spec(bad_secret)

            # Reserved env vars in final_scorer_env MUST be refused.
            bad_reserved = json.loads(json.dumps(spec))
            bad_reserved["final_scorer_env"] = {"LD_PRELOAD": "/tmp/evil.so"}
            with self.assertRaisesRegex(ValueError, "Reserved"):
                validate_package_spec(bad_reserved)

            # Unknown keys rejected.
            bad_unknown = json.loads(json.dumps(spec))
            bad_unknown["vm_tier"] = "large"
            with self.assertRaisesRegex(ValueError, "Unknown"):
                validate_package_spec(bad_unknown)

    def test_rule_5_refuses_evaluator_research_strictly_with_no_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            spec = _base_spec(
                source=root / "prob",
                source_sha=HEX_ZERO,
                tools=root / "tools",
                tools_sha=HEX_ZERO,
                harness_dir=root / "harness",
                output=root / "out",
            )
            spec["interactive_evaluation"] = {"enabled": True, "mode": "score"}
            validated = validate_package_spec(spec)

            def_with_research = {
                "evaluator": {
                    "candidate_path": "submission",
                    "build": ["python", "/b.py"],
                    "score": ["python", "/s.py"],
                    "research": ["python", "/r.py"],
                }
            }
            with self.assertRaisesRegex(ValueError, "evaluator.research"):
                validate_interactive_policy(def_with_research, validated)

            # Without evaluator.research, mode="score" is permitted.
            def_no_research = {
                "evaluator": {
                    "candidate_path": "submission",
                    "build": ["python", "/b.py"],
                    "score": ["python", "/s.py"],
                }
            }
            validate_interactive_policy(def_no_research, validated)

    def test_rule_3_tools_and_source_hash_verification_and_no_checks_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)

            # Tampered tools_sha256 fails closed before importing.
            with self.assertRaisesRegex(ValueError, "tools digest mismatch"):
                load_verified_tools(tools_dir, "f" * 64)

            author, checks, contract = load_verified_tools(tools_dir, tools_sha)

            # Source with checks.json succeeds on exact hash and fails on mismatch.
            prob_dir = root / "prob-with-checks"
            source_sha = _make_fake_problem(prob_dir, include_checks=True)
            with self.assertRaisesRegex(ValueError, "source digest mismatch"):
                load_verified_source(author, prob_dir, root / "snap-bad", "e" * 64)
            defn = load_verified_source(author, prob_dir, root / "snap-ok", source_sha)
            self.assertEqual(defn["id"], "demo-problem")

            # Source WITHOUT checks.json (downloaded package.tar bundle) also succeeds cleanly.
            bundle_dir = root / "prob-bundle"
            bundle_sha = _make_fake_problem(bundle_dir, include_checks=False)
            defn_bundle = load_verified_source(author, bundle_dir, root / "snap-bundle", bundle_sha)
            self.assertEqual(defn_bundle["id"], "demo-problem")

    def test_rule_3_host_capacity_and_stage_timeout_fail_closed_without_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)
            _, _, contract = load_verified_tools(tools_dir, tools_sha)
            spec = validate_package_spec(
                _base_spec(
                    source=root / "p",
                    source_sha=HEX_ZERO,
                    tools=tools_dir,
                    tools_sha=tools_sha,
                    harness_dir=root / "h",
                    output=root / "o",
                )
            )
            env = {
                "limits": {
                    "candidate": {"cpus": 1, "memory_mib": 512, "timeout_seconds": 60},
                    "scorer": {"cpus": 1, "memory_mib": 2048, "timeout_seconds": 12000},
                }
            }
            # Exact fit succeeds (non-interactive: max(2,4)=4 CPUs, max(2048,12288)+2048=14336 MiB).
            req = validate_host_capacity(spec, env, {"cpus": 4, "memory_mib": 14336}, contract)
            self.assertEqual(req, {"cpus": 4, "memory_mib": 14336})

            # Insufficient memory fails closed.
            with self.assertRaisesRegex(ValueError, "Insufficient Docker host capacity"):
                validate_host_capacity(spec, env, {"cpus": 8, "memory_mib": 14000}, contract)

            # Interactive with 2 slots requires 2 + 2*4 = 10 CPUs, 2048 + 2*12288 + 2048 = 28672 MiB.
            spec_ie = json.loads(json.dumps(spec))
            spec_ie["interactive_evaluation"]["enabled"] = True
            spec_ie["interactive_evaluation"]["max_parallel"] = 2
            with self.assertRaisesRegex(ValueError, "Insufficient Docker host capacity"):
                validate_host_capacity(spec_ie, env, {"cpus": 8, "memory_mib": 32768}, contract)
            req_ie = validate_host_capacity(spec_ie, env, {"cpus": 10, "memory_mib": 28672}, contract)
            self.assertEqual(req_ie, {"cpus": 10, "memory_mib": 28672})

            # Shorter final_evaluation_timeout_seconds than candidate+scorer fails closed (no 300s cap!).
            spec_short = json.loads(json.dumps(spec))
            spec_short["limits"]["final_evaluation_timeout_seconds"] = 300
            with self.assertRaisesRegex(ValueError, "shorter than"):
                validate_host_capacity(spec_short, env, {"cpus": 8, "memory_mib": 32768}, contract)

            # Under-declared resources.evaluator_slot against declared per-slot requirement fails closed!
            env_protected = {
                "limits": env["limits"],
                "protected_stages": {
                    "proof": {"limits": {"cpus": 4, "memory_mib": 10240}},
                },
            }
            # Declared per-slot is 1+4=5 CPUs and 2048+10240=12288 MiB; spec only declared 4 CPUs.
            with self.assertRaisesRegex(ValueError, "smaller than the problem's declared per-slot"):
                validate_host_capacity(spec, env_protected, {"cpus": 16, "memory_mib": 32768}, contract)

            spec_under_mem = json.loads(json.dumps(spec))
            spec_under_mem["resources"]["evaluator_slot"] = {"cpus": 5, "memory_mib": 4096}
            with self.assertRaisesRegex(ValueError, "smaller than the problem's declared per-slot"):
                validate_host_capacity(spec_under_mem, env_protected, {"cpus": 16, "memory_mib": 32768}, contract)

    def test_final_score_engine_injects_final_scorer_env_strictly_on_output_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools_dir = root / "openrsi-problems"
            tools_sha = _make_fake_tools(tools_dir)
            author, checks, _ = load_verified_tools(tools_dir, tools_sha)
            out_dir = root / "out"
            out_dir.mkdir()
            engine = make_final_score_engine(
                checks,
                author,
                {"limits": {}},
                out_dir,
                final_scorer_env={"CONSENSUS_SEED_KEY": "top-secret"},
                deadline_seconds=120,
            )
            # Before begin_final_grading, NEVER injected even on /output.
            engine.run(IMG_A, ["echo"], [], "/output", {}, user="20001:20001")
            self.assertNotIn("CONSENSUS_SEED_KEY", engine.run_calls[-1]["env"])

            engine.begin_final_grading()
            try:
                # Candidate stage (/work) MUST NOT receive final_scorer_env.
                engine.run(IMG_A, ["build"], [], "/work", {}, user="10000:10000")
                self.assertNotIn("CONSENSUS_SEED_KEY", engine.run_calls[-1]["env"])

                # Scorer stage (/output) DOES receive final_scorer_env.
                engine.run(IMG_A, ["score"], [], "/output", {"OPENRSI_BROKER": "1"}, user="20001:20001")
                self.assertEqual(engine.run_calls[-1]["env"]["CONSENSUS_SEED_KEY"], "top-secret")
                self.assertEqual(engine.run_calls[-1]["env"]["OPENRSI_BROKER"], "1")

                # Collision with trusted runtime env fails closed.
                with self.assertRaisesRegex(ValueError, "collides"):
                    engine.run(IMG_A, ["score"], [], "/output", {"CONSENSUS_SEED_KEY": "other"}, user="20001:20001")
            finally:
                engine.end_final_grading()

    def test_mocked_run_package_writes_all_fixed_output_files_and_validates_cli(self) -> None:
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
                source=prob_dir,
                source_sha=source_sha,
                tools=tools_dir,
                tools_sha=tools_sha,
                harness_dir=harness_dir,
                output=output_dir,
            )
            spec["final_scorer_env"] = {"HELD_OUT_SEED": "abc123"}

            author, checks, _ = load_verified_tools(tools_dir, tools_sha)

            def fake_docker(*args, timeout=60):
                if args[:2] == ("image", "inspect"):
                    return json.dumps([{"Id": args[2], "Os": "linux", "Architecture": "arm64", "Config": {}}])
                if args[:1] == ("inspect",):
                    return json.dumps({"Running": False, "Error": "", "ExitCode": 0})
                return ""

            with patch.object(author, "docker", side_effect=fake_docker):
                # First test validate_only=True.
                val = run_package(spec, validate_only=True)
                self.assertTrue(val["valid"])
                self.assertEqual(val["required_capacity"], {"cpus": 4, "memory_mib": 14336})
                self.assertFalse(output_dir.exists())

                # Now run full offline package flow.
                result = run_package(spec)

            self.assertEqual(result["evaluation"]["status"], "evaluated")
            self.assertEqual(result["evaluation"]["score"], 42)
            self.assertTrue((output_dir / "usage/events.jsonl").is_file())
            self.assertTrue((output_dir / "usage/summary.json").is_file())
            self.assertTrue((output_dir / "candidate/sol.txt").is_file())
            self.assertTrue((output_dir / "harness.json").is_file())
            self.assertTrue((output_dir / "result.json").is_file())
            self.assertTrue((output_dir / "record.json").is_file())
            self.assertTrue((output_dir / "logs").is_dir())
            record = json.loads((output_dir / "record.json").read_text(encoding="utf-8"))
            self.assertEqual(record["type"], "package-run")
            self.assertEqual(record["data"]["evaluation"]["score"], 42)
            self.assertEqual(record["data"]["usage"]["model_accounting_state"], "settled")

    def test_gateway_env_builder_for_live_and_offline_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            spec = _base_spec(
                source=root / "p",
                source_sha=HEX_ZERO,
                tools=root / "t",
                tools_sha=HEX_ZERO,
                harness_dir=root / "h",
                output=root / "o",
            )
            spec["limits"]["max_model_credits"] = 12.5
            spec["model_access"] = {
                "mode": "live",
                "primary_model": {"provider": "openai", "name": "gpt-6-astra", "reasoning_effort": "high"},
                "allowed_models": [["openai", "gpt-6-astra"]],
                "max_parallel_requests": 3,
                "pricing_file": str(root / "pricing.yaml"),
            }
            validated = validate_package_spec(spec)
            gw_env = build_gateway_environment(
                validated,
                env={"score": {"direction": "minimize"}},
                evaluator_port=8090,
            )
            self.assertEqual(gw_env["MAX_MODEL_USD"], "12.5")
            self.assertEqual(gw_env["DUNGENESS_MAX_PARALLEL_REQUESTS"], "3")
            self.assertEqual(gw_env["DUNGENESS_CREDENTIALS_FILE"], "/run/dungeness/credentials.json")
            self.assertEqual(gw_env["MODEL_PRICING_PATH"], "/run/dungeness/pricing.yaml")
            self.assertEqual(gw_env["DUNGENESS_EVALUATOR_PORT"], "8090")
            self.assertEqual(gw_env["DUNGENESS_EVALUATOR_TIMEOUT_SECONDS"], "12060")
            # Matches dungeness run (compiler.py): actual-spend admission keeps bounded requests off by default.
            self.assertEqual(gw_env["DUNGENESS_BOUNDED_REQUESTS"], "0")

            # Explicit max_model_tokens enables bounded requests for standard API routes,
            # but never for openai-chatgpt (whose Codex endpoint rejects max_output_tokens).
            spec_tok = json.loads(json.dumps(spec))
            spec_tok["limits"]["max_model_tokens"] = 50000
            gw_env_tok = build_gateway_environment(
                validate_package_spec(spec_tok), env={"score": {"direction": "minimize"}}
            )
            self.assertEqual(gw_env_tok["DUNGENESS_BOUNDED_REQUESTS"], "1")

            spec_codex = json.loads(json.dumps(spec_tok))
            spec_codex["model_access"] = {
                "mode": "live",
                "primary_model": {"provider": "openai-chatgpt", "name": "gpt-6-sol", "reasoning_effort": "high"},
                "allowed_models": [["openai-chatgpt", "gpt-6-sol"]],
                "max_parallel_requests": 2,
                "codex_auth_file": str(root / "auth.json"),
            }
            gw_env_codex = build_gateway_environment(
                validate_package_spec(spec_codex), env={"score": {"direction": "minimize"}}
            )
            self.assertEqual(gw_env_codex["DUNGENESS_BOUNDED_REQUESTS"], "0")

    def test_openai_chatgpt_gateway_does_not_inject_max_output_tokens(self) -> None:
        import asyncio
        import httpx

        sys.path.insert(0, str(REPO / "services/gateway"))
        sys.path.insert(0, str(REPO / "services/gateway/tests"))
        import test_gateway  # noqa: F401
        import gateway
        from gateway_runtime import Gateway

        async def _check() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                auth_path = root / "auth.json"
                auth_path.write_text(
                    json.dumps({"tokens": {"access_token": "tok-test", "account_id": "acct-test"}}),
                    encoding="utf-8",
                )
                auth_path.chmod(0o600)
                usage_dir = root / "usage"
                usage_dir.mkdir(mode=0o700)

                spec = _base_spec(
                    source=root / "p",
                    source_sha=HEX_ZERO,
                    tools=root / "t",
                    tools_sha=HEX_ZERO,
                    harness_dir=root / "h",
                    output=root / "o",
                )
                spec["limits"]["max_model_credits"] = 2.0
                spec["model_access"] = {
                    "mode": "live",
                    "primary_model": {"provider": "openai-chatgpt", "name": "gpt-6-sol", "reasoning_effort": "medium"},
                    "allowed_models": [["openai-chatgpt", "gpt-6-sol"]],
                    "max_parallel_requests": 2,
                    "codex_auth_file": str(auth_path),
                }
                gw_env = build_gateway_environment(
                    validate_package_spec(spec), env={"score": {"direction": "minimize"}}
                )
                gw_env["TESTBED_USAGE_DIR"] = str(usage_dir)
                gw_env["DUNGENESS_CHATGPT_AUTH_FILE"] = str(auth_path)
                gw_env.pop("DUNGENESS_CREDENTIALS_FILE", None)

                forwarded_bodies: list[dict] = []

                def upstream_transport(request: httpx.Request) -> httpx.Response:
                    forwarded_bodies.append(json.loads(request.read()))
                    return httpx.Response(
                        200,
                        json={
                            "id": "resp-codex-1",
                            "status": "completed",
                            "output": [],
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                        },
                    )

                with patch.dict(os.environ, gw_env):
                    runtime = Gateway()
                    await runtime.client.aclose()
                    runtime.client = httpx.AsyncClient(
                        transport=httpx.MockTransport(upstream_transport), follow_redirects=False
                    )
                    try:
                        with patch.object(gateway, "gateway", runtime):
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=gateway.app),
                                base_url="http://gateway",
                            ) as client:
                                resp = await client.post(
                                    "/model/chatgpt/v1/responses",
                                    json={
                                        "model": "gpt-6-sol",
                                        "instructions": "Be brief.",
                                        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
                                        "store": False,
                                    },
                                )
                                self.assertEqual(resp.status_code, 200, resp.text)
                    finally:
                        await runtime.evaluator.aclose()
                        await runtime.client.aclose()

                self.assertEqual(len(forwarded_bodies), 1)
                self.assertNotIn("max_output_tokens", forwarded_bodies[0])

        asyncio.run(_check())

    def test_cli_run_package_fails_closed_on_bad_spec_without_needing_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_spec = Path(tmp) / "bad.json"
            bad_spec.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k in {"PATH", "SYSTEMROOT"}}
            env["HOME"] = tmp
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, str(REPO / "dungeness"), "run-package", str(bad_spec), "--validate-only"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("schema_version", proc.stderr)


if __name__ == "__main__":
    unittest.main()
