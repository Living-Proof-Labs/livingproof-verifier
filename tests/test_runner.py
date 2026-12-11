# SPDX-License-Identifier: Apache-2.0
"""Unit tests for verification runner, UUIDv7, FAIL vs execution error, and provenance."""

import hashlib
import json
import sys
import uuid
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import RUN_FORMAT

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    VerificationExecutionError,
    run_verification,
)
from livingproof_verifier.uuidv7 import uuid7


def _write_fake_evaluator(tmp_path: Path, name: str = "fake_eval") -> Path:
    mod_dir = tmp_path / "mods"
    mod_dir.mkdir(exist_ok=True)
    (mod_dir / f"{name}.py").write_text(
        """
import argparse, json, sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
parser.add_argument("--out-dir", type=Path)
parser.add_argument("--media", type=Path)
args = parser.parse_args()

data = json.loads(args.manifest.read_text(encoding="utf-8"))
if data.get("refuse"):
    print("refused input", file=sys.stderr)
    sys.exit(2)
if data.get("crash"):
    print("unexpected crash", file=sys.stderr)
    sys.exit(3)

payload = {
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": data.get("eval_id", "fake"), "version": "1.2.3"},
    "conclusion": data.get("verdict", "PASS"),
}
if args.out:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload), encoding="utf-8")
elif args.out_dir:
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "trial-01.json").write_text(json.dumps(payload), encoding="utf-8")
""".strip(),
        encoding="utf-8",
    )
    return mod_dir


def _write_config(
    tmp_path: Path,
    manifest_data: dict,
    evaluators: list[dict],
    extra_trial: dict | None = None,
) -> Path:
    manifest = tmp_path / "evidence" / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(manifest_data), encoding="utf-8")
    trial = {"name": "unit-trial", "evidence_manifest": "evidence/manifest.json"}
    if extra_trial:
        trial.update(extra_trial)
    cfg = {
        "format": CONFIG_FORMAT,
        "trial": trial,
        "provenance": {"commit": "abc1234"},
        "evaluators": evaluators,
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def test_uuid7_format_and_time_ordering():
    u1 = uuid.UUID(uuid7(1_700_000_000_000))
    u2 = uuid.UUID(uuid7(1_700_000_000_001))
    assert u1.version == 7
    assert u2.version == 7
    assert str(u1) < str(u2)


def test_pass_and_fail_verdicts_stay_distinct_from_execution_errors(monkeypatch, tmp_path):
    mod_dir = _write_fake_evaluator(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(mod_dir))

    evaluator = {
        "id": "fake",
        "grading": "robot",
        "entrypoint": {"module": "fake_eval"},
        "arguments": ["{evidence_manifest}", "--out", "{result}"],
        "exit_codes": {"0": "result", "2": "refused"},
        "result": "livingproof-evaluator-result/2.0.0",
    }

    pass_cfg = _write_config(tmp_path / "pass", {"verdict": "PASS"}, [evaluator])
    pass_out = tmp_path / "pass" / "out"
    res = CliRunner().invoke(verify, ["run", "--config", str(pass_cfg), "--output", str(pass_out)])
    assert res.exit_code == 0, res.output
    run_files = list(pass_out.glob("runs/*/run.json"))
    assert len(run_files) == 1
    doc = json.loads(run_files[0].read_text(encoding="utf-8"))
    assert doc["format"] == RUN_FORMAT
    assert doc["verdict"] == "PASS"
    assert doc["evaluators"][0]["version"] == "1.2.3"
    (manifest_ref,) = [a for a in doc["artifacts"] if a["role"] == "evidence-manifest"]
    assert len(manifest_ref["sha256"]) == 64
    assert doc["provenance"]["commit"] == "abc1234"
    assert doc["provenance"]["config_ref"] == "config.json"

    fail_cfg = _write_config(tmp_path / "fail", {"verdict": "FAIL"}, [evaluator])
    fail_out = tmp_path / "fail" / "out"
    res = CliRunner().invoke(verify, ["run", "--config", str(fail_cfg), "--output", str(fail_out)])
    assert res.exit_code == 0, res.output
    fail_files = list(fail_out.glob("runs/*/run.json"))
    assert len(fail_files) == 1
    fail_doc = json.loads(fail_files[0].read_text(encoding="utf-8"))
    assert fail_doc["verdict"] == "FAIL"

    crash_cfg = _write_config(tmp_path / "crash", {"crash": True}, [evaluator])
    crash_out = tmp_path / "crash" / "out"
    res = CliRunner().invoke(
        verify, ["run", "--config", str(crash_cfg), "--output", str(crash_out)]
    )
    assert res.exit_code == 1
    assert "failed to execute" in res.output
    assert not crash_out.exists()

    refuse_cfg = _write_config(tmp_path / "refuse", {"refuse": True}, [evaluator])
    refuse_out = tmp_path / "refuse" / "out"
    res = CliRunner().invoke(
        verify, ["run", "--config", str(refuse_cfg), "--output", str(refuse_out)]
    )
    assert res.exit_code == 1
    assert "refused inputs" in res.output
    assert not refuse_out.exists()


def test_refuses_two_robot_graders(tmp_path):
    evaluator_a = {
        "id": "a",
        "grading": "robot",
        "entrypoint": {"module": "missing_a"},
        "arguments": ["{evidence_manifest}", "--out", "{result}"],
        "exit_codes": {"0": "result"},
    }
    evaluator_b = {
        "id": "b",
        "grading": "robot",
        "entrypoint": {"module": "missing_b"},
        "arguments": ["{evidence_manifest}", "--out", "{result}"],
        "exit_codes": {"0": "result"},
    }
    cfg = _write_config(tmp_path, {}, [evaluator_a, evaluator_b])
    with pytest.raises(VerificationExecutionError, match="At most one evaluator may grade"):
        run_verification(cfg, tmp_path / "out")


def test_supports_result_dir_and_conditional_args(monkeypatch, tmp_path):
    mod_dir = _write_fake_evaluator(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(mod_dir))
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    evaluator = {
        "id": "dir-eval",
        "grading": "none",
        "entrypoint": {"module": "fake_eval"},
        "arguments": [
            "{evidence_manifest}",
            {"if": "media_dir", "then": ["--media", "{media_dir}"]},
            "--out-dir",
            "{result_dir}",
        ],
        "exit_codes": {"0": "result"},
    }
    cfg = _write_config(
        tmp_path, {"verdict": "PASS"}, [evaluator], extra_trial={"media_dir": "media"}
    )
    outcome = run_verification(cfg, tmp_path / "out")
    assert outcome.verdict == "PASS"
    (artifact_id,) = outcome.result["evaluators"][0]["artifacts"]
    (artifact,) = [a for a in outcome.result["artifacts"] if a["id"] == artifact_id]
    assert artifact["path"] == "evaluators/dir-eval/trial-01.json"
    assert artifact["trial"] == "trial-01"
    assert sys.executable


def _sim_evaluator() -> dict:
    return {
        "id": "fake",
        "grading": "none",
        "entrypoint": {"module": "fake_eval"},
        "arguments": ["{evidence_manifest}", "--out", "{result}"],
        "exit_codes": {"0": "result"},
        "result": "livingproof-evaluator-result/2.0.0",
    }


def _recorded_manifest(outcome) -> tuple[Path, dict]:
    artifacts = outcome.result["artifacts"]
    (artifact,) = [item for item in artifacts if item["role"] == "evidence-manifest"]
    path = outcome.result_path.parent / artifact["path"]
    return path, json.loads(path.read_text(encoding="utf-8"))


_PLACEHOLDER = {
    "format": "livingproof-hallway-evidence/2.0.0",
    "id": "stock-hallway",
    "plan": {"trials": {"count": 3}},
    "trials": {"count": 3, "results": []},
}


def _assert_no_count_or_numbered_slot(recorded: dict, run_folder: Path) -> None:
    """Fail if a trial count or a ``trial-01`` path is written again."""
    plan = recorded.get("plan")
    if isinstance(plan, dict) and isinstance(plan.get("trials"), dict):
        assert "count" not in plan["trials"]
    trials = recorded.get("trials")
    if isinstance(trials, dict):
        assert "count" not in trials
        assert "results" not in trials
    assert "trial-01" not in json.dumps(recorded)
    for path in run_folder.rglob("*"):
        assert "trial-01" not in path.as_posix()


def test_recorded_manifest_names_the_one_trial(monkeypatch, tmp_path):
    from livingproof_results import verify_run

    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    configured = {
        **_PLACEHOLDER,
        "plan": {"trials": {"count": 3}, "command_speed": 0.5},
    }
    cfg = _write_config(tmp_path, configured, [_sim_evaluator()])
    source = tmp_path / "evidence" / "manifest.json"
    source_bytes = source.read_bytes()
    outcome = run_verification(cfg, tmp_path / "out", sim="mock")
    manifest_path, recorded = _recorded_manifest(outcome)
    run_folder = outcome.result_path.parent
    # run.json keeps trial.name and gains no new field. The manifest name is that name.
    assert set(outcome.result["trial"]) == {"name"}
    name = outcome.result["trial"]["name"]
    assert name == "unit-trial"
    trial = recorded["trial"]
    assert trial["name"] == name
    assert trial["path"] == f"trials/{name}/trial.json"
    assert trial["outcome"] == "PASS"
    evidence = manifest_path.parent / trial["path"]
    assert evidence.is_file()
    assert trial["sha256"] == hashlib.sha256(evidence.read_bytes()).hexdigest()
    observations = json.loads(evidence.read_text(encoding="utf-8"))
    assert isinstance(observations, list) and observations
    assert set(observations[0]) == {"step", "time_s", "values"}
    assert recorded["id"] == "stock-hallway"
    assert recorded["format"] == "livingproof-hallway-evidence/2.0.0"
    assert recorded["plan"] == {"command_speed": 0.5}
    assert "trials" not in recorded
    _assert_no_count_or_numbered_slot(recorded, run_folder)
    assert source.read_bytes() == source_bytes
    verify_run(run_folder)


def test_closed_loop_trial_records_pass_and_ends_on_time_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, _PLACEHOLDER, [_sim_evaluator()], extra_trial={"duration_s": 0.2})
    outcome = run_verification(cfg, tmp_path / "out", robot="mock", sim="mock")
    manifest_path, recorded = _recorded_manifest(outcome)
    trial = recorded["trial"]
    assert trial["name"] == outcome.result["trial"]["name"]
    assert trial["path"] == f"trials/{trial['name']}/trial.json"
    evidence_path = manifest_path.parent / trial["path"]
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert isinstance(evidence, dict)
    assert set(evidence) == {"end", "observations"}
    assert evidence["end"] == "time_limit"
    # trial.outcome is the robot-capability-specs result (PASS, FAIL or ERROR), not the end.
    assert trial["outcome"] == "PASS"
    assert trial["sha256"] == hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    _assert_no_count_or_numbered_slot(recorded, outcome.result_path.parent)
    observations = evidence["observations"]
    assert isinstance(observations, list) and observations
    assert set(observations[0]) == {"step", "time_s", "values"}


def test_open_loop_simulator_trial_records_pass_without_an_ending(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, _PLACEHOLDER, [_sim_evaluator()], extra_trial={"duration_s": 0.2})
    outcome = run_verification(cfg, tmp_path / "out", sim="mock")
    manifest_path, recorded = _recorded_manifest(outcome)
    trial = recorded["trial"]
    assert trial["name"] == outcome.result["trial"]["name"]
    assert trial["path"] == f"trials/{trial['name']}/trial.json"
    # A completed open-loop trial executed as planned: PASS, with no end (no stop reason).
    assert trial["outcome"] == "PASS"
    evidence = json.loads((manifest_path.parent / trial["path"]).read_text(encoding="utf-8"))
    assert (
        trial["sha256"]
        == hashlib.sha256((manifest_path.parent / trial["path"]).read_bytes()).hexdigest()
    )
    assert isinstance(evidence, list) and evidence
    assert "end" not in evidence[0]


def test_run_without_simulator_keeps_the_configured_manifest(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, _PLACEHOLDER, [_sim_evaluator()])
    source = tmp_path / "evidence" / "manifest.json"
    source_bytes = source.read_bytes()
    outcome = run_verification(cfg, tmp_path / "out", sim=None)
    _path, recorded = _recorded_manifest(outcome)
    assert recorded == _PLACEHOLDER
    assert recorded["trials"]["count"] == 3
    assert recorded["trials"]["results"] == []
    assert source.read_bytes() == source_bytes
    assert outcome.result["trial"] == {"name": "unit-trial"}


def test_run_without_simulator_does_not_add_trial_counts(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    configured = {"format": "livingproof-hallway-evidence/2.0.0", "id": "plain"}
    cfg = _write_config(tmp_path, configured, [_sim_evaluator()])
    source = tmp_path / "evidence" / "manifest.json"
    source_bytes = source.read_bytes()
    outcome = run_verification(cfg, tmp_path / "out")
    _path, recorded = _recorded_manifest(outcome)
    assert recorded == configured
    assert source.read_bytes() == source_bytes
    assert "count" not in json.dumps(recorded)
    assert "trial-01" not in json.dumps(recorded)
    assert outcome.result["trial"] == {"name": "unit-trial"}


def test_readme_records_the_named_trial_instead_of_trial_counts():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "sets `plan.trials.count` and `trials.count`" not in readme
    assert "trial-01" not in readme
    assert "trials/<name>/trial.json" in readme


def test_run_verification_records_the_simulator_through_the_api(monkeypatch, tmp_path):
    from livingproof_results import verify_run
    from livingproof_sim import describe_sim

    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    world = {"id": "unit-world", "version": "0.1.0"}
    cfg = _write_config(tmp_path, {"verdict": "PASS"}, [_sim_evaluator()], {"world": world})
    outcome = run_verification(cfg, tmp_path / "out", sim="mock")
    info = describe_sim("mock")
    assert outcome.result["provenance"]["simulator"] == {
        "name": "mock",
        "distribution": info.distribution,
        "version": info.version,
        "entry_point": info.entry_point,
    }
    paths = [a["path"] for a in outcome.result["artifacts"] if a["role"] == "observation"]
    assert paths == ["trials/unit-trial/observation/sim-observations.mcap"]
    verify_run(outcome.result_path.parent)


def test_run_verification_records_the_resolved_robot_name(monkeypatch, tmp_path):
    from livingproof_results import assert_conforms, verify_run

    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, {"verdict": "PASS"}, [_sim_evaluator()])
    outcome = run_verification(cfg, tmp_path / "out", robot="mock")
    assert outcome.result["provenance"]["robot"] == {"name": "mock"}
    verify_run(outcome.result_path.parent)
    assert_conforms(tmp_path / "out")
    assert_conforms(outcome.result_path.parent)


@pytest.mark.parametrize("robot", [None, ""])
def test_run_verification_without_robot_records_no_robot(monkeypatch, tmp_path, robot):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, {"verdict": "PASS"}, [_sim_evaluator()])
    outcome = run_verification(cfg, tmp_path / "out", robot=robot)
    assert "robot" not in outcome.result["provenance"]


@pytest.mark.parametrize("sim", [None, ""])
def test_run_verification_without_sim_records_no_simulator(monkeypatch, tmp_path, sim):
    monkeypatch.setenv("PYTHONPATH", str(_write_fake_evaluator(tmp_path)))
    cfg = _write_config(tmp_path, {"verdict": "PASS"}, [_sim_evaluator()])
    outcome = run_verification(cfg, tmp_path / "out", sim=sim)
    assert "simulator" not in outcome.result["provenance"]
    assert all(a["role"] != "observation" for a in outcome.result["artifacts"])


def test_unknown_sim_is_an_execution_error_naming_it(tmp_path):
    cfg = _write_config(tmp_path, {"verdict": "PASS"}, [_sim_evaluator()])
    with pytest.raises(VerificationExecutionError, match=r"simulator 'nope'.*Available"):
        run_verification(cfg, tmp_path / "out", sim="nope")
    assert not (tmp_path / "out").exists()
