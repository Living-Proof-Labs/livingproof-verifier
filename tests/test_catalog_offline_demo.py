# SPDX-License-Identifier: Apache-2.0
"""The offline catalog demo uses the scenario evaluator and requires real pose data (#180)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "catalog_offline_demo.py"
FIXTURE = ROOT / "tests" / "fixtures" / "catalog-offline-demo"


def _cli(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _private(output: Path) -> Path:
    return next(
        p.parent
        for p in output.rglob("run.json")
        if json.loads(p.read_text(encoding="utf-8"))["scenario"]["id"] == "customer-doorway-80cm"
    )


def test_prepared_demo_grades_delivered_and_builtin_scenarios_with_the_scenario_evaluator(
    tmp_path: Path,
) -> None:
    work, catalog = tmp_path / "work", tmp_path / "catalog"
    done = _cli(
        "prepare",
        "--repository",
        ROOT,
        "--work",
        work,
        "--catalog",
        catalog,
        "--evaluator-version",
        "2.8.4",
    )
    assert done.returncode == 0, done.stderr
    for key in ("private", "builtin"):
        config = json.loads((work / f"{key}-config.json").read_text(encoding="utf-8"))
        assert config["evaluators"] == [
            {"package": "livingproof-evaluator-scenario", "version": "2.8.4"}
        ]
        assert "fixture" not in config["trial"]["name"]
        assert config["catalog"]["scenarios"] == [str(catalog / "scenarios")]
    delivered = Path("scenarios/customer-doorway-80cm/parameters.json")
    assert (catalog / delivered).read_bytes() == (
        ROOT / "fixtures/catalog-demo" / delivered
    ).read_bytes()


def test_real_pose_runs_are_accepted_as_scenario_grades(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    done = _cli("check", "--output", output)
    assert done.returncode == 0, done.stderr
    assert "offline-private-customer-doorway-80cm" in done.stdout
    assert "offline-builtin-walk-hallway" in done.stdout

    # An honest FAIL from the scenario evaluator remains a valid scenario grade.
    private = _private(output)
    run_path = private / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run["verdict"] = "FAIL"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 0, done.stderr
    assert "offline-private-customer-doorway-80cm: verdict FAIL" in done.stdout


def test_fixture_evaluator_grade_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    run_path = _private(output) / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run["evaluators"][0]["id"] = "fixture-evaluator"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "not graded only by the scenario evaluator" in done.stderr


def test_stationary_mock_pose_and_altered_copy_are_refused(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    private = _private(output)
    manifest = json.loads((private / "evidence-manifest/manifest.json").read_text(encoding="utf-8"))
    trial_path = private / "evidence-manifest" / manifest["trial"]["path"]
    trial = json.loads(trial_path.read_text(encoding="utf-8"))
    for observation in trial["observations"]:
        observation["values"]["base_pose"]["position"] = [0.0, 0.0, 0.0]
    trial_path.write_text(json.dumps(trial), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "recorded base did not move" in done.stderr

    shutil.rmtree(output)
    shutil.copytree(FIXTURE, output)
    scenario = _private(output) / "scenario" / "parameters.json"
    scenario.write_bytes(scenario.read_bytes() + b" ")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "recorded scenario copy does not match" in done.stderr
