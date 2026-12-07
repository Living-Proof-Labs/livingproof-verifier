# SPDX-License-Identifier: Apache-2.0
"""Behaviour tests for the `livingproof verifier run` interface."""

import inspect
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT


def _runner() -> CliRunner:
    """Keep stderr separate on click 8.1 (the declared floor) and on 8.2+, which dropped mix_stderr."""
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


EVALUATOR_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""


def _descriptor(path: Path, eval_id: str, module: str) -> Path:
    path.write_text(
        json.dumps(
            {
                "id": eval_id,
                "grading": "robot",
                "entrypoint": {"module": module},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A config whose own evaluator cannot run, plus a working evaluator descriptor."""
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "iface_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))

    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    _descriptor(tmp_path / "from-config.json", "from-config", "iface_missing_module")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "iface", "evidence_manifest": "manifest.json"},
                "evaluators": [{"descriptor": "from-config.json"}],
            }
        ),
        encoding="utf-8",
    )
    working = _descriptor(tmp_path / "from-flag.json", "from-flag", "iface_eval")
    return {"config": config, "working": working, "out": tmp_path / "out"}


def _run(*args: str, env: dict[str, str] | None = None):
    return _runner().invoke(verify, ["run", *args], env=env)


def _run_json(out: Path) -> dict:
    (path,) = out.glob("runs/*/run.json")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("prog_name", ["livingproof verifier", "livingproof-verifier"])
def test_help_shows_full_interface(prog_name):
    result = _runner().invoke(verify, ["run", "--help"], prog_name=prog_name)
    assert result.exit_code == 0
    assert f"Usage: {prog_name} run" in result.output
    options = ["--config", "--output", "--evaluator", "--scenario", "--robot", "--result-file"]
    positions = [result.output.index(f"  {opt} ") for opt in options]
    assert positions == sorted(positions), "options are documented in interface order"
    for opt in options:
        assert f"LIVINGPROOF_VERIFIER_{opt[2:].upper().replace('-', '_')}" in result.output
    assert result.output.count("not wired yet") == 2
    assert "Exit codes:" in result.output


@pytest.mark.parametrize(
    ("args", "missing"),
    [(["--output", "out"], "--config"), (["--config", "{config}"], "--output")],
)
def test_config_and_output_are_required(workspace, args, missing):
    args = [a.format(config=workspace["config"]) for a in args]
    result = _run(*args)
    assert result.exit_code == 2
    assert missing in result.stderr


def test_config_alone_is_used_without_flags(workspace):
    result = _run("--config", str(workspace["config"]), "--output", str(workspace["out"]))
    assert result.exit_code == 1
    assert "from-config" in result.stderr
    assert not (workspace["out"] / "runs").exists()


def test_evaluator_flag_overrides_config(workspace):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
    )
    assert result.exit_code == 0, result.output
    doc = _run_json(workspace["out"])
    assert [e["id"] for e in doc["evaluators"]] == ["from-flag"]
    assert doc["verdict"] == "PASS"


def test_evaluator_flag_is_repeatable(workspace, tmp_path):
    second = _descriptor(tmp_path / "second.json", "second", "iface_eval")
    second_spec = json.loads(second.read_text(encoding="utf-8"))
    second_spec["grading"] = "none"
    second.write_text(json.dumps(second_spec), encoding="utf-8")
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        "--evaluator",
        str(second),
    )
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag", "second"]


@pytest.mark.parametrize("flag", ["--scenario", "--robot"])
def test_placeholder_flag_is_accepted_with_a_warning(workspace, flag):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        flag,
        "placeholder-value",
    )
    assert result.exit_code == 0, result.output
    assert f"{flag} is not wired yet" in result.stderr
    assert "not wired yet" not in result.stdout
    assert len(list(workspace["out"].glob("runs/*/run.json"))) == 1


def test_config_and_output_env_vars_are_used(workspace):
    env = {
        "LIVINGPROOF_VERIFIER_CONFIG": str(workspace["config"]),
        "LIVINGPROOF_VERIFIER_OUTPUT": str(workspace["out"]),
        "LIVINGPROOF_VERIFIER_EVALUATOR": str(workspace["working"]),
    }
    result = _run(env=env)
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag"]


def test_evaluator_env_var_is_space_separated(workspace, tmp_path):
    second = _descriptor(tmp_path / "second.json", "second", "iface_eval")
    second.write_text(
        second.read_text(encoding="utf-8").replace('"robot"', '"none"'), encoding="utf-8"
    )
    env = {"LIVINGPROOF_VERIFIER_EVALUATOR": f"{workspace['working']} {second}"}
    result = _run("--config", str(workspace["config"]), "--output", str(workspace["out"]), env=env)
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag", "second"]


@pytest.mark.parametrize("name", ["SCENARIO", "ROBOT"])
def test_placeholder_env_vars_are_accepted_with_a_warning(workspace, name):
    env = {f"LIVINGPROOF_VERIFIER_{name}": "from-env"}
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert f"--{name.lower()} is not wired yet; 'from-env'" in result.stderr


def test_flags_beat_env_vars(workspace, tmp_path):
    env_out = tmp_path / "env-out"
    env = {
        "LIVINGPROOF_VERIFIER_CONFIG": str(tmp_path / "missing.json"),
        "LIVINGPROOF_VERIFIER_OUTPUT": str(env_out),
        "LIVINGPROOF_VERIFIER_EVALUATOR": str(tmp_path / "from-config.json"),
        "LIVINGPROOF_VERIFIER_SCENARIO": "env-scenario",
        "LIVINGPROOF_VERIFIER_ROBOT": "env-robot",
        "LIVINGPROOF_VERIFIER_RESULT_FILE": str(tmp_path / "env-result.env"),
    }
    flag_result = tmp_path / "flag-result.env"
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        "--scenario",
        "flag-scenario",
        "--robot",
        "flag-robot",
        "--result-file",
        str(flag_result),
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag"]
    assert not env_out.exists()
    assert "'flag-scenario'" in result.stderr and "'flag-robot'" in result.stderr
    assert "env-" not in result.stderr
    assert flag_result.is_file()
    assert not (tmp_path / "env-result.env").exists()


def _read_result_file(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("via_env", [False, True])
def test_result_file_gives_run_json_path_and_verdict(workspace, tmp_path, via_env):
    result_file = tmp_path / "nested" / "result.env"
    args = [
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
    ]
    env = None
    if via_env:
        env = {"LIVINGPROOF_VERIFIER_RESULT_FILE": str(result_file)}
    else:
        args += ["--result-file", str(result_file)]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.output
    values = _read_result_file(result_file)
    run_json = json.loads(Path(values["run_json"]).read_text(encoding="utf-8"))
    assert values["verdict"] == run_json["verdict"] == "PASS"
    assert values["run_id"] == run_json["id"]


def test_result_file_is_not_left_behind_when_the_run_cannot_execute(workspace, tmp_path):
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--result-file",
        str(result_file),
    )
    assert result.exit_code == 1
    assert not result_file.exists()
