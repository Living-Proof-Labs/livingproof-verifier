# SPDX-License-Identifier: Apache-2.0
"""The verifier's written results conform to the shared run.json contract.

``assert_conforms`` runs on the results folder a run produces and on each run
folder inside it. The guard tests fail when either call is removed.
"""

import json
import sys
import tomllib
from pathlib import Path

import pytest
from livingproof_results import assert_conforms
from packaging.requirements import Requirement
from packaging.version import Version

from livingproof_verifier.runner import CONFIG_FORMAT, run_verification

ROOT = Path(__file__).resolve().parents[1]
RESULTS_FLOOR = Version("2.6.0")  # first release with provenance.simulator
SIM_FLOOR = Version("1.2.0")  # first release with livingproof.sims, load_sim and describe_sim

EVALUATOR_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
parser.add_argument("--out-dir", type=Path)
args = parser.parse_args()
data = json.loads(args.manifest.read_text(encoding="utf-8"))
payload = {
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": "conform", "version": "1.0.0"},
    "conclusion": data.get("verdict", "PASS"),
}
if args.out:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload), encoding="utf-8")
if args.out_dir:
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("trial-a.json", "trial-b.json"):
        (args.out_dir / name).write_text(json.dumps(payload), encoding="utf-8")
"""


@pytest.fixture
def evaluator_env(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "conform_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    return tmp_path


def _config(base: Path, *, mode: str = "result", manifest: dict | None = None) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.json").write_text(json.dumps(manifest or {}), encoding="utf-8")
    target = "{result}" if mode == "result" else "{result_dir}"
    flag = "--out" if mode == "result" else "--out-dir"
    cfg = {
        "format": CONFIG_FORMAT,
        "trial": {"name": "walk-hallway", "evidence_manifest": "manifest.json"},
        "provenance": {"commit": "abc1234"},
        "evaluators": [
            {
                "id": "conform",
                "grading": "robot",
                "entrypoint": {"module": "conform_eval"},
                "arguments": ["{evidence_manifest}", flag, target],
                "exit_codes": {"0": "result"},
                "result": "livingproof-evaluator-result/2.0.0",
            }
        ],
    }
    path = base / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def _run_dirs(output: Path) -> list[Path]:
    return sorted(path for path in (output / "runs").iterdir() if (path / "run.json").is_file())


def _results_dependency() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    (dependency,) = [
        item for item in project["dependencies"] if item.startswith("livingproof-results")
    ]
    return dependency


def test_livingproof_results_floor_is_at_least_2_6_0():
    requirement = Requirement(_results_dependency())
    (floor,) = [spec.version for spec in requirement.specifier if spec.operator == ">="]
    assert Version(floor) >= RESULTS_FLOOR


def test_livingproof_sim_floor_is_at_least_1_2_0():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    (dependency,) = [
        item for item in project["dependencies"] if Requirement(item).name == "livingproof-sim"
    ]
    requirement = Requirement(dependency)
    assert requirement.url is None, "livingproof-sim must come from a release, not a URL"
    (floor,) = [spec.version for spec in requirement.specifier if spec.operator == ">="]
    assert Version(floor) >= SIM_FLOOR


def test_written_results_and_each_run_folder_conform(evaluator_env):
    output = evaluator_env / "out"
    passed = run_verification(
        _config(evaluator_env / "single", manifest={"verdict": "PASS"}), output
    )
    failed = run_verification(
        _config(evaluator_env / "directory", mode="dir", manifest={"verdict": "FAIL"}), output
    )

    # Produced results folder, then each run folder the writer stored in it.
    assert_conforms(output)
    for outcome in (passed, failed):
        assert_conforms(output / "runs" / outcome.run_id)

    assert _run_dirs(output) == [
        output / "runs" / passed.run_id,
        output / "runs" / failed.run_id,
    ]
    assert passed.verdict == "PASS"
    assert failed.verdict == "FAIL"


def _record_assert_conforms(monkeypatch) -> list[Path]:
    seen: list[Path] = []

    def spy(folder: Path) -> None:
        seen.append(Path(folder))

    monkeypatch.setattr(sys.modules[__name__], "assert_conforms", spy)
    return seen


def test_fails_if_results_folder_assert_conforms_is_removed(evaluator_env, monkeypatch):
    seen = _record_assert_conforms(monkeypatch)
    test_written_results_and_each_run_folder_conform(evaluator_env)
    assert evaluator_env / "out" in seen


def test_fails_if_run_folder_assert_conforms_is_removed(evaluator_env, monkeypatch):
    seen = _record_assert_conforms(monkeypatch)
    test_written_results_and_each_run_folder_conform(evaluator_env)
    output = evaluator_env / "out"
    assert sorted(path for path in seen if path != output) == _run_dirs(output)
