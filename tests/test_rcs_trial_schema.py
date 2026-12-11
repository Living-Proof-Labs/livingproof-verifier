# SPDX-License-Identifier: Apache-2.0
"""The recorded ``trial`` meets the robot-capability-specs run manifest schema (rcs#179).

That schema's ``trial`` is exactly ``{name, path, sha256, outcome}`` (``additionalProperties``
false) with ``outcome`` PASS, FAIL or ERROR. Every simulator trial the verifier records, on
every path, must validate: closed-loop and open-loop PASS, mission-failure FAIL and the
ERROR paths. The schemas are the vendored copies in ``tests/fixtures/rcs`` (see SOURCE.md).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from livingproof_results import assert_conforms, verify_run
from referencing import Registry, Resource

from livingproof_verifier import runner
from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification

RCS = Path(__file__).resolve().parent / "fixtures" / "rcs"
TRIAL = "unit-trial"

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


def _trial_validator() -> Draft202012Validator:
    schemas = [
        json.loads((RCS / name).read_text(encoding="utf-8"))
        for name in ("run-manifest.schema.json", "robot-profile.schema.json")
    ]
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas
    )
    run_manifest_id = schemas[0]["$id"]
    return Draft202012Validator({"$ref": f"{run_manifest_id}#/properties/trial"}, registry=registry)


def _config(tmp_path: Path, monkeypatch, **trial) -> Path:
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "rcs_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (tmp_path / "manifest.json").write_text(
        json.dumps({"format": "livingproof-hallway-evidence/2.0.0", "trials": {"count": 1}}),
        encoding="utf-8",
    )
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "rcs",
                "grading": "robot",
                "entrypoint": {"module": "rcs_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": TRIAL, "evidence_manifest": "manifest.json", **trial},
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _failing_mock(monkeypatch, *, run: bool = False, stop: bool = False) -> None:
    """Resolve the built-in mock simulator, with its ``run`` or ``stop`` made to raise."""
    resolve = runner._resolve_sim

    def resolve_failing(name: str):
        sim, info = resolve(name)

        class Failing:
            def setup(self, config):
                return sim.setup(config)

            def run(self, trial):
                if run:
                    raise RuntimeError("run exploded")
                return sim.run(trial)

            def run_with_robot(self, trial, robot):
                return sim.run_with_robot(trial, robot)

            def stop(self):
                sim.stop()
                if stop:
                    raise RuntimeError("stop exploded")

        return Failing(), info

    monkeypatch.setattr(runner, "_resolve_sim", resolve_failing)


def _only_run(out: Path) -> Path:
    (run_json,) = out.glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(out)
    return run_json


def _recorded_trial(run_json: Path) -> dict:
    """The recorded manifest's ``trial``, with its sha256 checked against the trial file."""
    run = json.loads(run_json.read_text(encoding="utf-8"))
    (artifact,) = [a for a in run["artifacts"] if a["role"] == "evidence-manifest"]
    manifest_path = run_json.parent / artifact["path"]
    trial = json.loads(manifest_path.read_text(encoding="utf-8"))["trial"]
    trial_file = manifest_path.parent / trial["path"]
    assert trial["sha256"] == hashlib.sha256(trial_file.read_bytes()).hexdigest()
    assert trial["name"] == run["trial"]["name"] == TRIAL
    return trial


def _assert_meets_rcs_schema(trial: dict, outcome: str) -> None:
    errors = [error.message for error in _trial_validator().iter_errors(trial)]
    assert errors == [], errors
    assert set(trial) == {"name", "path", "sha256", "outcome"}
    assert trial["outcome"] == outcome


def test_the_vendored_schema_rejects_what_v12_wrote():
    """The check has teeth: v12's ``time_limit``, a missing outcome and an extra key fail."""
    good = {"name": TRIAL, "path": f"trials/{TRIAL}/trial.json", "sha256": "a" * 64}
    validator = _trial_validator()
    assert validator.is_valid({**good, "outcome": "PASS"})
    for bad in (good, {**good, "outcome": "time_limit"}, {**good, "outcome": "PASS", "end": "x"}):
        assert not validator.is_valid(bad), bad


def test_closed_loop_pass_meets_the_rcs_schema(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch, duration_s=0.2)
    outcome = run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    _assert_meets_rcs_schema(_recorded_trial(_only_run(tmp_path / "out")), "PASS")
    assert outcome.verdict == "PASS"


def test_closed_loop_mission_failure_meets_the_rcs_schema(tmp_path, monkeypatch):
    from livingproof_sim import StopRequest

    def stop_on_3(tick, _sensors):
        return (
            StopRequest(reason="hallway.stays-upright", tick=3, detail="tipped")
            if tick == 3
            else None
        )

    monkeypatch.setattr(runner, "_request_stop", stop_on_3)
    config = _config(tmp_path, monkeypatch, duration_s=0.2)
    outcome = run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    assert outcome.verdict == "FAIL"
    _assert_meets_rcs_schema(_recorded_trial(_only_run(tmp_path / "out")), "FAIL")


def test_closed_loop_error_meets_the_rcs_schema(tmp_path, monkeypatch):
    _failing_mock(monkeypatch, stop=True)
    config = _config(tmp_path, monkeypatch, duration_s=0.2)
    with pytest.raises(VerificationExecutionError, match="stop exploded"):
        run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    _assert_meets_rcs_schema(_recorded_trial(_only_run(tmp_path / "out")), "ERROR")


def test_open_loop_pass_meets_the_rcs_schema(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    outcome = run_verification(config, tmp_path / "out", sim="mock")
    assert outcome.verdict == "PASS"
    _assert_meets_rcs_schema(_recorded_trial(_only_run(tmp_path / "out")), "PASS")


@pytest.mark.parametrize(
    ("fails", "message"),
    [({"run": True}, "run exploded"), ({"stop": True}, "stop exploded")],
)
def test_open_loop_error_meets_the_rcs_schema(tmp_path, monkeypatch, fails, message):
    _failing_mock(monkeypatch, **fails)
    config = _config(tmp_path, monkeypatch)
    with pytest.raises(VerificationExecutionError, match=message):
        run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    _assert_meets_rcs_schema(_recorded_trial(_only_run(tmp_path / "out")), "ERROR")
