#!/usr/bin/env python3
"""Real-Docker end-to-end verification for dungeness run-package + interactive /evaluate.

Proves (with zero paid LLM calls and explicit timeouts):
1. Network isolation: harness on --internal agent_internal cannot reach internet or
   dev-scorer:8090 directly; no Docker socket or held-out secrets in harness.
2. Live /evaluate round-trip: harness -> gateway_evaluator.py -> eval-bridge
   (problem_internal) -> host HostEvalDispatcher -> problem_check.score.
3. Single ordered ledger in usage/events.jsonl (evaluation.refunded + evaluation.completed).
4. Independent final grading overrides interactive score and cleans up all containers/networks.
5. Rule 5 (evaluator.research refusal) and Rule 6 (final_scorer_env refusal in interactive mode,
   strict final-scorer-only injection in non-interactive mode).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from dungeness.package.runner import run_package, tools_digest

DEFAULT_TOOLS = REPO_ROOT.parent / "openrsi-problems"


def _docker(*args: str, timeout: int = 120) -> str:
    proc = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])} failed:\n{proc.stderr[-2000:]}")
    return proc.stdout.strip()


def _source_digest(folder: Path) -> str:
    files = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            rel = path.relative_to(folder).as_posix()
            files[rel] = (path.read_bytes(), bool(path.stat().st_mode & 0o111))
    inventory = [
        {"path": k, "sha256": hashlib.sha256(v[0]).hexdigest(), "executable": v[1]}
        for k, v in sorted(files.items())
    ]
    return hashlib.sha256(
        json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _write_synthetic_problem(folder: Path, *, with_research: bool = False) -> str:
    (folder / "content/problem").mkdir(parents=True)
    (folder / "content/workspace/submission").mkdir(parents=True)
    (folder / "content/problem/description.md").write_text("# Synthetic Test Problem\n", encoding="utf-8")
    (folder / "content/workspace/submission/sol.txt").write_text("999\n", encoding="utf-8")

    evaluator: dict[str, object] = {
        "candidate_path": "submission",
        "build": ["python", "/opt/problem/build.py"],
        "score": ["python", "/opt/problem/score.py"],
    }
    if with_research:
        evaluator["research"] = ["python", "/opt/problem/score.py"]

    (folder / "definition.json").write_text(
        json.dumps(
            {
                "id": "synthetic-pkg-eval",
                "release": "v1",
                "title": "Synthetic Package Eval",
                "description": "Integration test package for dungeness run-package.",
                "evaluator": evaluator,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (folder / "environment.json").write_text(
        json.dumps(
            {
                "version": 1,
                "requirements": {
                    "os": "linux",
                    "architecture": ["arm64", "amd64"],
                    "capabilities": ["offline-v1", "two-stage-data-v1", "initial-workspace-v1"],
                    "minimum_free_disk_mib": 128,
                },
                "dependencies": None,
                "limits": {
                    "harness": {"cpus": 1, "memory_mib": 256, "timeout_seconds": 120},
                    "candidate": {"cpus": 1, "memory_mib": 256, "timeout_seconds": 30},
                    "scorer": {"cpus": 1, "memory_mib": 256, "timeout_seconds": 30},
                },
                "artifact": {
                    "format": "ASCII integer",
                    "schema_version": "1",
                    "max_bytes": 1024,
                },
                "score": {
                    "name": "synthetic_cost",
                    "unit": "points",
                    "kind": "integer",
                    "direction": "minimize",
                },
                "verification_gaps": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return _source_digest(folder)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tools",
        type=Path,
        default=DEFAULT_TOOLS,
        help="path to openrsi-problems checkout",
    )
    parser.add_argument(
        "--gateway-image",
        help="existing gateway image ID (sha256:...) to reuse instead of building",
    )
    args = parser.parse_args()

    tools_dir = args.tools.resolve()
    if not (tools_dir / "script/problem_check.py").is_file():
        raise SystemExit(f"openrsi-problems checkout not found at {tools_dir}")
    t_sha = tools_digest(tools_dir)

    daemon_arch = _docker("info", "--format", "{{.Architecture}}")
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(daemon_arch, daemon_arch)
    if arch not in ("arm64", "amd64"):
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"

    tags_to_remove: list[str] = []
    suffix = uuid.uuid4().hex[:12]

    try:
        with tempfile.TemporaryDirectory(prefix="dungeness-pkg-e2e-") as tmp:
            root = Path(tmp).resolve()

            # 1. Build (or inspect) the real Dungeness gateway image.
            if args.gateway_image:
                gateway_image = args.gateway_image
                base_ref = f"dungeness-pkg-e2e-base:{suffix}"
                _docker("image", "tag", gateway_image, base_ref)
                tags_to_remove.append(base_ref)
            else:
                gw_tag = f"dungeness-pkg-e2e-gateway:{suffix}"
                tags_to_remove.append(gw_tag)
                print(">> building Dungeness gateway image", flush=True)
                _docker(
                    "build",
                    "--platform",
                    f"linux/{arch}",
                    "--tag",
                    gw_tag,
                    str(REPO_ROOT / "services/gateway"),
                    timeout=300,
                )
                gateway_image = _docker("image", "inspect", "--format", "{{.Id}}", gw_tag)
                base_ref = gw_tag

            # 2. Build synthetic evaluator image FROM gateway_image (fast, no network pulls).
            eval_ctx = root / "eval-ctx"
            eval_ctx.mkdir()
            (eval_ctx / "build.py").write_text(
                """import os, pathlib, sys
assert "HELD_OUT_BONUS" not in os.environ, "secret leaked into candidate build stage!"
text = (pathlib.Path("/candidate/sol.txt").read_text(encoding="utf-8")).strip()
if text == "invalid":
    print("candidate compile error: invalid syntax on line 1", file=sys.stderr)
    sys.exit(1)
int(text)
pathlib.Path("/work/submission").write_text(text + "\\n", encoding="utf-8")
""",
                encoding="utf-8",
            )
            (eval_ctx / "score.py").write_text(
                """import json, os, pathlib
val = int(pathlib.Path("/input/submission").read_text(encoding="utf-8").strip())
bonus = int(os.environ.get("HELD_OUT_BONUS", "0"))
final = val + bonus
pathlib.Path("/output/result.json").write_text(
    json.dumps({"status": "evaluated", "score": final, "metrics": {"raw": val, "bonus": bonus}}),
    encoding="utf-8",
)
""",
                encoding="utf-8",
            )
            (eval_ctx / "Dockerfile").write_text(
                f"""FROM {base_ref}
USER root
RUN mkdir -p /opt/problem
COPY build.py score.py /opt/problem/
RUN chmod 0555 /opt/problem/build.py /opt/problem/score.py
""",
                encoding="utf-8",
            )
            eval_tag = f"dungeness-pkg-e2e-eval:{suffix}"
            tags_to_remove.append(eval_tag)
            print(">> building synthetic evaluator image", flush=True)
            _docker("build", "--platform", f"linux/{arch}", "--tag", eval_tag, str(eval_ctx), timeout=120)
            evaluator_image = _docker("image", "inspect", "--format", "{{.Id}}", eval_tag)

            # 3. Build synthetic harness image FROM gateway_image.
            harness_ctx = root / "harness-ctx"
            harness_ctx.mkdir()
            (harness_ctx / "harness.json").write_text(
                json.dumps(
                    {
                        "kind": "harness",
                        "execution": {
                            "interface": "openrsi-exec-v1",
                            "dockerfile": "Dockerfile",
                            "entrypoint": ["python", "/opt/harness/run.py"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            (harness_ctx / "run.py").write_text(
                """import json, os, pathlib, socket, subprocess, sys, urllib.error, urllib.request

assert not pathlib.Path("/var/run/docker.sock").exists(), "docker socket mounted in harness!"
assert "HELD_OUT_BONUS" not in os.environ, "held-out secret leaked into harness!"

# Verify direct access to dev-scorer (problem_internal) is blocked.
try:
    socket.create_connection(("dev-scorer", 8090), timeout=1)
    raise AssertionError("harness reached dev-scorer directly across problem_internal!")
except OSError:
    pass

# Verify internet egress is blocked (--internal / --network none).
try:
    socket.create_connection(("1.1.1.1", 80), timeout=1)
    raise AssertionError("harness reached external internet!")
except OSError:
    pass

cand_file = pathlib.Path(os.environ["CANDIDATE_PATH"]) / "sol.txt"
eval_url = os.environ.get("OPENRSI_EVALUATE_URL")
if eval_url:
    # 1. Query status via /run/openrsi/evaluate --status
    st = json.loads(subprocess.check_output(["python", "/run/openrsi/evaluate", "--status"], text=True, timeout=15))
    assert st["submissions_limit"] == 5 and st["submissions_used"] == 0, st

    # 2. Malformed tar -> 400 + refunded
    req = urllib.request.Request(eval_url + "/score", data=b"corrupt-tar", headers={"Content-Type": "application/x-tar"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=15)
        raise AssertionError("expected 400 on corrupt tar")
    except urllib.error.HTTPError as err:
        assert err.code == 400, err.code
    st_after_400 = json.loads(subprocess.check_output(["python", "/run/openrsi/evaluate", "--status"], text=True, timeout=15))
    assert st_after_400["submissions_used"] == 0, st_after_400

    # 3. Invalid candidate -> status='invalid' with bounded candidate detail
    cand_file.write_text("invalid\\n", encoding="utf-8")
    inv = json.loads(subprocess.check_output(["python", "/run/openrsi/evaluate", "--json"], text=True, timeout=60))
    assert inv["status"] == "invalid", inv
    assert "candidate compile error" in (inv.get("detail") or ""), inv

    # 4. Valid candidate -> score=500
    cand_file.write_text("500\\n", encoding="utf-8")
    ok = json.loads(subprocess.check_output(["python", "/run/openrsi/evaluate", "--json"], text=True, timeout=60))
    assert ok["status"] == "ok" and ok["score"] == 500, ok
    assert ok["submissions_remaining"] == 3, ok

# 5. Write a DIFFERENT final candidate (score=250) to prove independent final grading decides.
cand_file.write_text("250\\n", encoding="utf-8")
print("harness finished cleanly", flush=True)
""",
                encoding="utf-8",
            )
            (harness_ctx / "Dockerfile").write_text(
                f"""FROM {base_ref}
USER root
RUN mkdir -p /opt/harness
COPY run.py /opt/harness/run.py
RUN chmod 0555 /opt/harness/run.py
""",
                encoding="utf-8",
            )
            harness_tag = f"dungeness-pkg-e2e-harness:{suffix}"
            tags_to_remove.append(harness_tag)
            print(">> building synthetic harness image", flush=True)
            _docker("build", "--platform", f"linux/{arch}", "--tag", harness_tag, str(harness_ctx), timeout=120)
            harness_image = _docker("image", "inspect", "--format", "{{.Id}}", harness_tag)

            # 4. Write synthetic problem (without and with evaluator.research).
            prob_dir = root / "problem"
            prob_sha = _write_synthetic_problem(prob_dir, with_research=False)
            research_dir = root / "problem-research"
            research_sha = _write_synthetic_problem(research_dir, with_research=True)

            base_spec = {
                "schema_version": 1,
                "run_id": f"e2e-interactive-{suffix}",
                "package": {
                    "source": str(prob_dir),
                    "tools": str(tools_dir),
                    "source_sha256": prob_sha,
                    "tools_sha256": t_sha,
                    "evaluator_image": evaluator_image,
                    "gateway_image": gateway_image,
                    "architecture": arch,
                },
                "harness": {
                    "source_dir": str(harness_ctx),
                    "image": harness_image,
                },
                "resources": {
                    "workspace": {"cpus": 1, "memory_mib": 256, "storage_mib": 512},
                    "evaluator_slot": {"cpus": 1, "memory_mib": 256},
                    "system_overhead_mib": 128,
                },
                "limits": {
                    "max_seconds": 120,
                    "max_model_credits": 0,
                    "max_model_tokens": None,
                    "final_evaluation_timeout_seconds": 120,
                },
                "interactive_evaluation": {
                    "enabled": True,
                    "mode": "score",
                    "max_parallel": 1,
                    "submissions_limit": 5,
                    "timeout_seconds": 60,
                    "max_source_bytes": 1024 * 1024,
                },
                "model_access": {"mode": "offline"},
                "final_scorer_env": {},
                "output": str(root / "out-interactive"),
            }

            # Check 1: Full interactive E2E run!
            print(">> [1/4] running interactive E2E package run", flush=True)
            result = run_package(base_spec)
            assert result["evaluation"] == {
                "status": "evaluated",
                "score": 250,
                "metrics": {"raw": 250, "bonus": 0},
            }, result
            out_ie = root / "out-interactive"
            record = json.loads((out_ie / "record.json").read_text(encoding="utf-8"))
            assert record["data"]["evaluation"]["score"] == 250, record
            assert record["data"]["evaluation"]["interactive_enabled"] is True, record
            assert record["data"]["evaluation"]["interactive_submissions_used"] == 2, record
            assert record["data"]["evaluation"]["interactive_best_score"] == 500, record

            events = [
                json.loads(line)
                for line in (out_ie / "usage/events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            seqs = [e["sequence"] for e in events if e.get("sequence") is not None]
            assert seqs == sorted(seqs) and len(seqs) >= 3, events
            kinds = [(e.get("source"), e.get("kind"), e.get("data", {}).get("status"), e.get("data", {}).get("score"))
                     for e in events if e.get("source") == "evaluator"]
            assert kinds == [
                ("evaluator", "evaluation.refunded", None, None),
                ("evaluator", "evaluation.completed", "invalid", None),
                ("evaluator", "evaluation.completed", "ok", 500),
            ], kinds

            # Verify no leaked run containers or networks remain.
            leftover_c = _docker("ps", "-a", "--filter", "name=dungeness-pkg-", "--format", "{{.Names}}")
            assert not leftover_c, f"Leaked containers: {leftover_c}"
            leftover_n = _docker("network", "ls", "--filter", "name=dungeness-pkg-", "--format", "{{.Name}}")
            assert not leftover_n, f"Leaked networks: {leftover_n}"

            # Check 2: Rule 6 secret refusal in interactive mode.
            print(">> [2/4] verifying Rule 6 secret refusal in interactive mode", flush=True)
            secret_ie = json.loads(json.dumps(base_spec))
            secret_ie["final_scorer_env"] = {"HELD_OUT_BONUS": "10"}
            secret_ie["output"] = str(root / "out-secret-refused")
            try:
                run_package(secret_ie)
                raise AssertionError("Expected Rule 6 refusal for interactive + final_scorer_env")
            except ValueError as err:
                assert "final_scorer_env" in str(err), err

            # Check 3: Rule 5 evaluator.research refusal in interactive mode.
            print(">> [3/4] verifying Rule 5 evaluator.research refusal", flush=True)
            research_ie = json.loads(json.dumps(base_spec))
            research_ie["package"]["source"] = str(research_dir)
            research_ie["package"]["source_sha256"] = research_sha
            research_ie["output"] = str(root / "out-research-refused")
            try:
                run_package(research_ie)
                raise AssertionError("Expected Rule 5 refusal for evaluator.research")
            except ValueError as err:
                assert "evaluator.research" in str(err), err

            # Check 4: Non-interactive run with final_scorer_env strictly isolated to final scorer.
            print(">> [4/4] verifying non-interactive run with final_scorer_env isolation", flush=True)
            final_only = json.loads(json.dumps(base_spec))
            final_only["run_id"] = f"e2e-final-secret-{suffix}"
            final_only["interactive_evaluation"] = {"enabled": False}
            final_only["final_scorer_env"] = {"HELD_OUT_BONUS": "10"}
            final_only["output"] = str(root / "out-final-secret")
            res_secret = run_package(final_only)
            assert res_secret["evaluation"] == {
                "status": "evaluated",
                "score": 260,
                "metrics": {"raw": 250, "bonus": 10},
            }, res_secret

            print(">> ALL 4 real-Docker E2E checks PASSED!", flush=True)
            return 0
    finally:
        for tag in reversed(tags_to_remove):
            try:
                _docker("image", "rm", "-f", tag, timeout=30)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
