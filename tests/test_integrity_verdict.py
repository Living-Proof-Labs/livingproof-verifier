# SPDX-License-Identifier: Apache-2.0
"""A Run Integrity 2.0.0 result grades the run with its own test-system status.

livingproof-evaluator-result/2.0.0 integrity payloads carry no robot verdict. Their judgement is
integrity.run.test_system_status: COMPLETED is trusted, ERROR and INCONCLUSIVE are not. The run
verdict folds it with the other evaluators: any FAIL is FAIL, else any INCONCLUSIVE is
INCONCLUSIVE, else PASS.

Fixtures in tests/fixtures/integrity are byte copies of real results:
- run-integrity-3.0.10-g1-mujoco.json: Run Integrity 3.0.10's result in
  verification-report-template run 49125347948 (artifact
  livingproof-results-49125347948-1-g1-mujoco), which verifier 17.0.0 graded INCONCLUSIVE.
- simulation-broken.json and all-not-applicable.json: livingproof-evaluator-run v3.0.10
  (ad95dad) contract examples integrity/termination/simulation-broken and
  integrity/all-not-applicable.
- clean.json, completeness-preconditions-unmet.json, pins-none-checked.json,
  plan-conformance-no-lock.json, plan-conformance-preconditions-unmet.json and
  recording-no-media.json: the same tag's integrity/<name>/result.json examples (a "/" in the
  example path is "-" here). The last five read COMPLETED, success true and 100 with no
  applicable check, which evaluator-run says does not mean the run was trustworthy.
"""

import copy
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT

_FIXTURES = Path(__file__).parent / "fixtures" / "integrity"

# Each fake evaluator writes the JSON file at --payload verbatim as its result.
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


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def _scenario(verdicts: list[str]) -> dict:
    steps = [{"id": f"step-{i}", "verdict": v, "summary": "x"} for i, v in enumerate(verdicts)]
    return {
        "format": "livingproof-evaluator-result/1.1.0",
        "evaluator": {"id": "livingproof-scenario", "version": "2.0.0"},
        "scenario": {"trial_id": "g1-mujoco", "steps": steps},
    }


def _evaluator(eval_id: str, payload: Path, grading: str, fmt: str) -> dict:
    return {
        "id": eval_id,
        "grading": grading,
        "entrypoint": {"module": "fake_eval"},
        "arguments": ["{evidence_manifest}", "--payload", str(payload), "--out", "{result}"],
        "exit_codes": {"0": "result"},
        "result": fmt,
    }


def _run(tmp_path: Path, monkeypatch, integrity: dict, scenario: dict | None = None) -> dict:
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "fake_eval.py").write_text(_FAKE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    payloads = tmp_path / "payloads"
    payloads.mkdir()
    (payloads / "integrity.json").write_text(json.dumps(integrity), encoding="utf-8")
    (payloads / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
    evaluators = [
        _evaluator(
            "livingproof-run-integrity",
            payloads / "integrity.json",
            "none",
            "livingproof-evaluator-result/2.0.0",
        )
    ]
    if scenario is not None:
        evaluators.append(
            _evaluator(
                "livingproof-scenario",
                payloads / "scenario.json",
                "robot",
                "livingproof-evaluator-result/1.1.0",
            )
        )
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "g1-mujoco"},
                "provenance": {"commit": "abc1234"},
                "evaluators": evaluators,
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    res = CliRunner().invoke(verify, ["run", "--config", str(config), "--output", str(out)])
    assert res.exit_code == 0, res.output
    (run_json,) = out.glob("runs/*/run.json")
    return json.loads(run_json.read_text(encoding="utf-8"))


def _verdicts(doc: dict) -> dict[str, str]:
    return {record["id"]: record["verdict"] for record in doc["evaluators"]}


@pytest.mark.parametrize(
    ("integrity_fixture", "scenario_steps", "integrity_verdict", "run_verdict"),
    [
        # The real G1 run: a trusted test system and four passing steps is a PASS.
        ("run-integrity-3.0.10-g1-mujoco.json", ["PASS"] * 4, "PASS", "PASS"),
        # A trusted test system does not hide a robot FAIL.
        ("run-integrity-3.0.10-g1-mujoco.json", ["PASS", "FAIL"], "PASS", "FAIL"),
        # A trusted test system does not lift an inconclusive step.
        ("run-integrity-3.0.10-g1-mujoco.json", ["PASS", "INCONCLUSIVE"], "PASS", "INCONCLUSIVE"),
        # ERROR (a test-system finding) is untrusted: never PASS ...
        ("simulation-broken.json", ["PASS"] * 4, "INCONCLUSIVE", "INCONCLUSIVE"),
        # ... and FAIL still outranks it.
        ("simulation-broken.json", ["PASS", "FAIL"], "INCONCLUSIVE", "FAIL"),
        # INCONCLUSIVE (no check applicable) judged nothing: never PASS.
        ("all-not-applicable.json", ["PASS"] * 4, "INCONCLUSIVE", "INCONCLUSIVE"),
        ("all-not-applicable.json", ["FAIL"], "INCONCLUSIVE", "FAIL"),
    ],
)
def test_integrity_status_folds_into_the_run_verdict(
    tmp_path, monkeypatch, integrity_fixture, scenario_steps, integrity_verdict, run_verdict
):
    doc = _run(tmp_path, monkeypatch, _fixture(integrity_fixture), _scenario(scenario_steps))
    assert _verdicts(doc)["livingproof-run-integrity"] == integrity_verdict
    assert doc["verdict"] == run_verdict


def test_real_g1_integrity_result_alone_is_a_pass(tmp_path, monkeypatch):
    doc = _run(tmp_path, monkeypatch, _fixture("run-integrity-3.0.10-g1-mujoco.json"))
    assert doc["verdict"] == "PASS"
    (record,) = doc["evaluators"]
    assert record["version"] == "3.0.10"
    assert record["result_format"] == "livingproof-evaluator-result/2.0.0"


def _without(path: tuple[str, ...]):
    def edit(result: dict) -> None:
        target = result["integrity"]
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return edit


def _set(path: tuple, value):
    def edit(result: dict) -> None:
        target = result["integrity"]
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        _without(("run", "test_system_status")),
        _set(("run", "test_system_status"), "completed"),
        _set(("run", "test_system_status"), "PASS"),
        _without(("run", "success")),
        _set(("run", "success"), False),
        _set(("run", "success"), "true"),
        _set(("run", "conclusion"), "INCONCLUSIVE"),
        _set(("trials", 0, "test_system_status"), "ERROR"),
        _set(("trials",), []),
        _without(("trials",)),
    ],
    ids=[
        "status-missing",
        "status-lowercase",
        "status-unknown",
        "success-missing",
        "success-false",
        "success-not-boolean",
        "conclusion-present",
        "trial-error",
        "no-trials",
        "trials-missing",
    ],
)
def test_an_untrusted_or_incomplete_integrity_run_is_never_a_pass(tmp_path, monkeypatch, edit):
    result = copy.deepcopy(_fixture("run-integrity-3.0.10-g1-mujoco.json"))
    edit(result)
    doc = _run(tmp_path, monkeypatch, result, _scenario(["PASS"] * 4))
    assert _verdicts(doc)["livingproof-run-integrity"] == "INCONCLUSIVE"
    assert doc["verdict"] == "INCONCLUSIVE"


def test_the_clean_contract_example_is_a_pass(tmp_path, monkeypatch):
    doc = _run(tmp_path, monkeypatch, _fixture("clean.json"), _scenario(["PASS"] * 4))
    assert _verdicts(doc)["livingproof-run-integrity"] == "PASS"
    assert doc["verdict"] == "PASS"


@pytest.mark.parametrize(
    "example",
    [
        "completeness-preconditions-unmet.json",
        "pins-none-checked.json",
        "plan-conformance-no-lock.json",
        "plan-conformance-preconditions-unmet.json",
        "recording-no-media.json",
    ],
)
def test_a_completed_run_with_no_applicable_check_is_never_a_pass(tmp_path, monkeypatch, example):
    doc = _run(tmp_path, monkeypatch, _fixture(example), _scenario(["PASS"] * 4))
    assert _verdicts(doc)["livingproof-run-integrity"] == "INCONCLUSIVE"
    assert doc["verdict"] == "INCONCLUSIVE"


def test_a_completed_run_with_no_applicable_check_does_not_hide_a_fail(tmp_path, monkeypatch):
    doc = _run(tmp_path, monkeypatch, _fixture("pins-none-checked.json"), _scenario(["FAIL"]))
    assert _verdicts(doc)["livingproof-run-integrity"] == "INCONCLUSIVE"
    assert doc["verdict"] == "FAIL"


def _edit_checks(edit):
    def apply(result: dict) -> None:
        edit(result["integrity"])

    return apply


@pytest.mark.parametrize(
    "edit",
    [
        # An applicable check that did not succeed, though the run row says COMPLETED.
        _edit_checks(lambda i: i["checks"][0].update(success=False)),
        _edit_checks(lambda i: i["checks"][0].pop("success")),
        # Every check marked not applicable.
        _edit_checks(lambda i: [c.update(applicable=False) for c in i["checks"]]),
        _edit_checks(lambda i: i["checks"][0].update(applicable="true")),
        _edit_checks(lambda i: i["checks"].append("completeness")),
        _edit_checks(lambda i: i.update(checks=[])),
        _edit_checks(lambda i: i.pop("checks")),
        _edit_checks(lambda i: i.update(checks={"id": "completeness"})),
    ],
    ids=[
        "applicable-check-not-successful",
        "applicable-check-success-missing",
        "no-check-applicable",
        "applicable-not-boolean",
        "check-not-an-object",
        "no-checks",
        "checks-missing",
        "checks-not-a-list",
    ],
)
def test_the_checks_must_show_a_successful_applicable_check(tmp_path, monkeypatch, edit):
    result = copy.deepcopy(_fixture("run-integrity-3.0.10-g1-mujoco.json"))
    edit(result)
    doc = _run(tmp_path, monkeypatch, result, _scenario(["PASS"] * 4))
    assert _verdicts(doc)["livingproof-run-integrity"] == "INCONCLUSIVE"
    assert doc["verdict"] == "INCONCLUSIVE"


def test_a_failed_check_that_was_not_applicable_does_not_count(tmp_path, monkeypatch):
    result = copy.deepcopy(_fixture("run-integrity-3.0.10-g1-mujoco.json"))
    not_applicable = [c for c in result["integrity"]["checks"] if c["applicable"] is False]
    assert not_applicable
    not_applicable[0]["success"] = False
    doc = _run(tmp_path, monkeypatch, result, _scenario(["PASS"] * 4))
    assert _verdicts(doc)["livingproof-run-integrity"] == "PASS"
    assert doc["verdict"] == "PASS"
