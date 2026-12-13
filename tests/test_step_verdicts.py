# SPDX-License-Identifier: Apache-2.0
"""An evaluator result with per-step verdicts and no top-level verdict grades the run.

``livingproof-evaluator-result/1.1.0`` (the scenario evaluator's result) carries its grade only
in ``scenario.steps[].verdict``. The run verdict and the evaluator's recorded verdict fold those
steps: any FAIL is FAIL, else any INCONCLUSIVE or NOT_EVALUATED is INCONCLUSIVE, else PASS.
"""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT

# The scenario evaluator's fake writes the JSON file at --payload verbatim.
_FAKE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--payload", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
json.loads(args.manifest.read_text(encoding="utf-8"))
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(args.payload.read_text(encoding="utf-8"), encoding="utf-8")
""".strip()


def _scenario_result(verdicts: list[str]) -> dict:
    """A result shaped like livingproof-evaluator-scenario's 1.1.0 output: no top-level verdict."""
    ids = ["hallway-exit-reached", "hallway-lateral-limit", "hallway-wall-contact", "hallway-fall"]
    steps = []
    for index, verdict in enumerate(verdicts):
        step = {"id": ids[index % len(ids)], "verdict": verdict, "summary": f"step {index}"}
        if verdict == "NOT_EVALUATED":
            step["reason"] = "missing_threshold"
        steps.append(step)
    return {
        "format": "livingproof-evaluator-result/1.1.0",
        "evaluator": {
            "id": "livingproof-scenario",
            "version": "1.1.2",
            "kind": "scenario",
            "execution": "deterministic",
            "display_name": "Scenario",
            "publisher": "Living Proof Labs",
        },
        "inputs": [
            {"role": "observation", "uri": "trials/unit-trial/trial.json", "sha256": "0" * 64}
        ],
        "timestamps": {
            "started_at": "2026-12-12T07:00:00Z",
            "completed_at": "2026-12-12T07:00:01Z",
        },
        "scenario": {"trial_id": "unit-trial", "steps": steps},
        "descriptor": {
            "title": "Scenario",
            "short_title": "Scenario",
            "icon_accessible_name": "Scenario",
            "purpose": "Checks each step of the scenario against the limits in its spec.",
            "version": "1.1.2",
            "tier": "verdict",
            "findings": [],
        },
    }


def _run(tmp_path: Path, monkeypatch, result: dict) -> dict:
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "scenario_eval.py").write_text(_FAKE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    payload = tmp_path / "result.json"
    payload.write_text(json.dumps(result), encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "unit-trial"},
                "provenance": {"commit": "abc1234"},
                "evaluators": [
                    {
                        "id": "livingproof-scenario",
                        "grading": "robot",
                        "entrypoint": {"module": "scenario_eval"},
                        "arguments": [
                            "{evidence_manifest}",
                            "--payload",
                            str(payload),
                            "--out",
                            "{result}",
                        ],
                        "exit_codes": {"0": "result"},
                        "result": "livingproof-evaluator-result/1.1.0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    res = CliRunner().invoke(verify, ["run", "--config", str(config), "--output", str(out)])
    assert res.exit_code == 0, res.output
    (run_json,) = out.glob("runs/*/run.json")
    return json.loads(run_json.read_text(encoding="utf-8"))


def test_all_steps_pass_without_a_top_level_verdict_is_a_pass(tmp_path, monkeypatch):
    doc = _run(tmp_path, monkeypatch, _scenario_result(["PASS", "PASS", "PASS", "PASS"]))
    assert doc["verdict"] == "PASS"
    assert doc["evaluators"][0]["verdict"] == "PASS"
    assert doc["evaluators"][0]["version"] == "1.1.2"


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (["PASS", "FAIL", "PASS", "PASS"], "FAIL"),
        (["PASS", "PASS", "INCONCLUSIVE", "PASS"], "INCONCLUSIVE"),
        (["PASS", "NOT_EVALUATED", "PASS", "PASS"], "INCONCLUSIVE"),
        (["INCONCLUSIVE", "FAIL", "PASS", "NOT_EVALUATED"], "FAIL"),
        (["INCONCLUSIVE", "INCONCLUSIVE", "INCONCLUSIVE", "INCONCLUSIVE"], "INCONCLUSIVE"),
    ],
)
def test_step_verdicts_fold_into_the_run_verdict(tmp_path, monkeypatch, steps, expected):
    doc = _run(tmp_path, monkeypatch, _scenario_result(steps))
    assert doc["verdict"] == expected
    assert doc["evaluators"][0]["verdict"] == expected


def test_a_step_with_an_unknown_or_missing_verdict_is_not_a_pass(tmp_path, monkeypatch):
    result = _scenario_result(["PASS", "PASS"])
    result["scenario"]["steps"].append({"id": "extra", "verdict": "SKIPPED", "summary": "x"})
    result["scenario"]["steps"].append({"id": "bare", "summary": "no verdict"})
    doc = _run(tmp_path, monkeypatch, result)
    assert doc["verdict"] == "INCONCLUSIVE"


def test_no_steps_is_inconclusive(tmp_path, monkeypatch):
    result = _scenario_result([])
    doc = _run(tmp_path, monkeypatch, result)
    assert doc["verdict"] == "INCONCLUSIVE"
