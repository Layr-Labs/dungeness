"""Drive finalization and resume against an offline copy of run files."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from dungeness import compiler, records
from dungeness.execution.harbor import harbor_result_outcome

TERMINAL_STATUS = "VERIFY: damaged execution result prevented terminal run status"


def check(root: Path) -> None:
    fixture = root / "fixture"
    run_id = "prior"
    harbor_dir = Path("harbor") / run_id
    candidate_text = "saved candidate"
    candidate = fixture / harbor_dir / "trial/artifacts/workspace/repo/solution"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(candidate_text)
    records.write_json(fixture / "record.json", {
        "data": {"run_id": run_id, "status": "running", "metric": {"name": "fixture_score"}},
    })
    result_path = harbor_dir / "result.json"
    records.write_json(fixture / result_path, {"stats": {"n_completed_trials": 1}})
    score = 42
    metrics = {"fixture_score": score}
    events_path = Path("usage/events.jsonl")
    (fixture / events_path).parent.mkdir()
    event = {"kind": "evaluation.completed", "source": "evaluator",
             "data": {"status": "ok", "score": score, "best_score": score}}
    (fixture / events_path).write_text(json.dumps(event) + "\n", encoding="utf-8")

    runs = root / "runs"
    run = runs / "fixture" / run_id
    shutil.copytree(fixture, run)
    (run / result_path).write_text('{"stats":')
    (run / "usage/summary.json").write_text('{"usage":')
    with (run / events_path).open("ab") as events:
        events.write(b'{"kind":"evaluation.completed","data":{"message":"\xc3')
    stray = runs / "fixture/stray/record.json"
    stray.parent.mkdir()
    stray.write_text("[]")

    record_path = run / "record.json"
    try:
        records.finalize_run_record(
            record_path, status="completed", execution_outcome=harbor_result_outcome,
        )
    except Exception as error:
        raise AssertionError("VERIFY: finalization raised on damaged run files") from error
    data = records.read_json(record_path)["data"]
    assert data["status"] == "failed" and data.get("finished_at"), TERMINAL_STATUS
    assert data.get("error") == "The execution result could not be read.", (
        "VERIFY: damaged execution result did not record the read error"
    )
    assert data.get("metrics") == metrics, "VERIFY: evaluator score was not published"

    previous_runs_root = compiler.RUNS_ROOT
    try:
        compiler.RUNS_ROOT = runs
        resume = compiler.resolve_resume_source(run_id, [PurePosixPath("solution")], "maximize")
    except Exception as error:
        raise AssertionError("VERIFY: damaged run files prevented resume") from error
    finally:
        compiler.RUNS_ROOT = previous_runs_root
    assert resume["candidate_files"]["solution"].read_text() == candidate_text, (
        "VERIFY: resume did not recover the saved candidate"
    )
    assert resume["score_history"] == [score], "VERIFY: resume lost the completed evaluation"

    def interrupt_outcome(_result):
        raise KeyboardInterrupt

    record_path = fixture / "record.json"
    try:
        records.finalize_run_record(record_path, status="completed", execution_outcome=interrupt_outcome)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("VERIFY: finalization did not propagate the interruption")
    data = records.read_json(record_path)["data"]
    assert data["status"] == "failed" and data.get("finished_at"), (
        "VERIFY: interrupted finalization left the run without a terminal status"
    )
    assert data.get("metrics") == metrics, "VERIFY: interrupted finalization did not publish the evaluator score"
    assert data.get("error"), "VERIFY: interrupted finalization did not record an error"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="runtime-run-files-") as directory:
        check(Path(directory))
    print("Damaged run files preserve terminal status, score and resume.")
