# SPDX-License-Identifier: Apache-2.0
"""The bounded closed-loop system test's inputs, and what its simulator evidence must show (#73).

``tools/stage_system_test_inputs.py`` builds the inputs artifact the verify workflow gives the
shared system test. These tests stage it for the released hallway-open 0.2.0 document, run it
through the real verifier with the mock robot and simulator, and check the results with
``tools/check_system_sim.py --expect-end``.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from livingproof_verifier.runner import run_verification

ROOT = Path(__file__).resolve().parents[1]
WORLD = ROOT / "tests/fixtures/scenario/hallway-open.json"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tools/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stage = _load("stage_system_test_inputs")
checker = _load("check_system_sim")

EVALUATOR = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""


def _run(tmp_path: Path, monkeypatch, edit=None) -> Path:
    """Stage the inputs, run them with the mock robot and simulator; return run.json.

    The image supplies the mock evaluator the staged descriptor names; here a local one stands in.
    """
    config_path = stage.stage(WORLD, tmp_path / "inputs")
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "staged_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (config_path.parent / stage.EVALUATOR).write_text(
        json.dumps(
            {
                "id": "staged",
                "grading": "robot",
                "entrypoint": {"module": "staged_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    if edit is not None:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        edit(config)
        config_path.write_text(json.dumps(config), encoding="utf-8")
    return run_verification(config_path, tmp_path / "results", robot="mock", sim="mock").result_path


def test_the_staged_inputs_run_a_closed_loop_trial_to_its_time_limit(tmp_path, monkeypatch):
    run_json = _run(tmp_path, monkeypatch)
    found = checker.check_run(run_json, simulator="mock", expect_end="time_limit")
    assert found["end"] == "time_limit"
    assert found["messages"] > 2


def test_an_open_loop_trial_does_not_show_a_closed_loop_end(tmp_path, monkeypatch):
    def open_loop(config):
        del config["trial"]["duration_s"]

    run_json = _run(tmp_path, monkeypatch, open_loop)
    checker.check_run(run_json, simulator="mock")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(run_json, simulator="mock", expect_end="time_limit")


def test_another_end_than_the_expected_one_fails(tmp_path, monkeypatch):
    run_json = _run(tmp_path, monkeypatch)
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(run_json, simulator="mock", expect_end="mission-done")


def test_a_trial_file_that_does_not_match_its_listed_sha256_fails(tmp_path, monkeypatch):
    run_json = _run(tmp_path, monkeypatch)
    (trial,) = run_json.parent.glob("trials/*/evidence-manifest/trials/*/trial.json")
    record = json.loads(trial.read_text(encoding="utf-8"))
    record["end"] = "mission-done"
    trial.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(run_json, simulator="mock", expect_end="mission-done")


def test_main_checks_the_case_and_names_the_end_in_the_summary(tmp_path, monkeypatch, capsys):
    run_json = _run(tmp_path, monkeypatch)
    results = tmp_path / "downloaded"
    target = results / "verifier-bounded-results-pass-1-1"
    target.parent.mkdir()
    shutil.copytree(run_json.parents[2], target)
    args = [
        "--simulator", "mock", "--artifact-prefix", "verifier-bounded-results",
        "--case", "pass=PASS", "--expect-end", "time_limit", str(results),
    ]  # fmt: skip
    assert checker.main(args) == 0
    assert "time_limit" in capsys.readouterr().out
    assert checker.main([*args[:-2], "mission-done", str(results)]) == 1


def test_the_staged_mock_config_runs_without_an_evidence_manifest(tmp_path, monkeypatch):
    config_path = stage.stage(WORLD, tmp_path / "inputs").parent / stage.MOCK_CONFIG
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "evidence_manifest" not in config["trial"]
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "staged_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (config_path.parent / stage.EVALUATOR).write_text(
        json.dumps(
            {
                "id": "staged",
                "grading": "robot",
                "entrypoint": {"module": "staged_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    outcome = run_verification(config_path, tmp_path / "results", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    assert outcome.result["trial"] == {"name": stage.MOCK_TRIAL}


def test_a_world_without_boundaries_is_refused(tmp_path):
    world = json.loads(WORLD.read_text(encoding="utf-8"))
    del world["boundaries"]
    unbounded = tmp_path / "unbounded.json"
    unbounded.write_text(json.dumps(world), encoding="utf-8")
    with pytest.raises(stage.StageError):
        stage.stage(unbounded, tmp_path / "inputs")
    assert not (tmp_path / "inputs").exists()
    assert stage.main(["--world", str(unbounded), str(tmp_path / "inputs")]) == 1
    assert stage.main(["--world", str(WORLD), str(tmp_path / "inputs")]) == 0


def test_the_staged_world_is_a_byte_copy_of_the_given_document(tmp_path):
    config_path = stage.stage(WORLD, tmp_path)
    assert (tmp_path / stage.WORLD).read_bytes() == WORLD.read_bytes()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["trial"]["world"] == {"document": stage.WORLD}


def test_the_bounded_world_run_records_a_checked_boundary_check(tmp_path, monkeypatch):
    run_json = _run(tmp_path, monkeypatch)
    found = checker.check_run(
        run_json, simulator="mock", expect_end="time_limit", expect_boundary_check="checked"
    )
    assert found["boundary_check"] == "checked"


def test_a_world_without_boundaries_does_not_show_a_checked_boundary_check(tmp_path, monkeypatch):
    def unbounded(config):
        world = tmp_path / "inputs" / stage.WORLD
        document = json.loads(world.read_text(encoding="utf-8"))
        del document["boundaries"]
        world.write_text(json.dumps(document), encoding="utf-8")

    run_json = _run(tmp_path, monkeypatch, unbounded)
    checker.check_run(run_json, simulator="mock", expect_end="time_limit")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(run_json, simulator="mock", expect_boundary_check="checked")


def test_a_boundary_check_file_that_does_not_match_its_listed_sha256_fails(tmp_path, monkeypatch):
    run_json = _run(tmp_path, monkeypatch)
    (run_json.parent / "boundary-check.json").write_text(
        json.dumps({"status": "checked", "reason": None, "x": 1}), encoding="utf-8"
    )
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(run_json, simulator="mock", expect_boundary_check="checked")
