# SPDX-License-Identifier: Apache-2.0
"""Behaviour tests for the `livingproof verifier run` interface."""

import inspect
import json
import sys
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms

from livingproof_verifier import runner as verifier_runner
from livingproof_verifier.cli import run_command, verify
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
    assert result.output.count("not wired yet") == 1
    assert "load_robot" in result.output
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


def test_scenario_flag_is_accepted_with_a_warning(workspace):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        "--scenario",
        "placeholder-value",
    )
    assert result.exit_code == 0, result.output
    assert "--scenario is not wired yet" in result.stderr
    assert "not wired yet" not in result.stdout
    assert len(list(workspace["out"].glob("runs/*/run.json"))) == 1


def test_robot_mock_writes_a_conforming_run(workspace):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        "--robot",
        "mock",
    )
    assert result.exit_code == 0, result.stderr
    assert "not wired yet" not in (result.stderr or "")
    assert "not wired yet" not in result.output
    runs = list(workspace["out"].glob("runs/*/run.json"))
    assert len(runs) == 1
    assert_conforms(workspace["out"])
    assert_conforms(runs[0].parent)
    document = json.loads(runs[0].read_text(encoding="utf-8"))
    assert "robot" not in document
    assert "robot" not in document.get("provenance", {})
    assert {artifact["role"] for artifact in document["artifacts"]} == {
        "evaluator-result",
        "evidence-manifest",
    }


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


def test_scenario_env_var_is_accepted_with_a_warning(workspace):
    env = {"LIVINGPROOF_VERIFIER_SCENARIO": "from-env"}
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
    assert "--scenario is not wired yet; 'from-env'" in result.stderr


def test_robot_env_var_drives_mock_without_a_placeholder_warning(workspace):
    env = {"LIVINGPROOF_VERIFIER_ROBOT": "mock"}
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        env=env,
    )
    assert result.exit_code == 0, result.stderr
    assert "not wired yet" not in (result.stderr or "")
    assert len(list(workspace["out"].glob("runs/*/run.json"))) == 1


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
        "mock",
        "--result-file",
        str(flag_result),
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag"]
    assert not env_out.exists()
    assert "'flag-scenario'" in result.stderr
    assert "env-" not in result.stderr
    assert "env-robot" not in result.output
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


def test_robot_option_keeps_its_name_and_envvar():
    robot = next(param for param in run_command.params if "--robot" in param.opts)
    assert robot.name == "robot"
    assert list(robot.opts) == ["--robot"]
    assert robot.envvar == "LIVINGPROOF_VERIFIER_ROBOT"


SPY_ROBOT = textwrap.dedent(
    """\
    import os

    from livingproof_robot import RobotCapability, RobotObservation

    CALLS = []
    BUILT = 0


    class SpyRobot:
        def __getattribute__(self, name):
            CALLS.append(name)
            return object.__getattribute__(self, name)

        def capabilities(self):
            mode = os.environ.get("SPY_MODE", "")
            if mode == "raise-capabilities":
                raise RuntimeError("capabilities failed")
            if mode == "bad-capabilities":
                return ["not-a-capability"]
            return [RobotCapability(name="spy", version="1.0")]

        def apply(self, inputs):
            return None

        def observe(self):
            mode = os.environ.get("SPY_MODE", "")
            if mode == "raise-observe":
                raise RuntimeError("observe failed")
            if mode == "bad-observe":
                return {"time_s": 0.0}
            return RobotObservation(time_s=0.0, values={"seen": True})


    def build():
        global BUILT
        BUILT += 1
        return SpyRobot()
    """
)


def _register_spy(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a spy robot through real entry-point metadata on ``sys.path``."""
    directory.mkdir(parents=True, exist_ok=True)
    dist = directory / "spy_robot-0.0.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: spy-robot\nVersion: 0.0.0\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        "[livingproof.robots]\nspy = spy_robot:build\n",
        encoding="utf-8",
    )
    (directory / "spy_robot.py").write_text(SPY_ROBOT, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop("spy_robot", None)


def _assert_execution_failure(result, *needles: str) -> None:
    """A robot failure is Click's exit 1, with the message and no traceback.

    Click turns ``ClickException`` into ``SystemExit``. An exception that escapes
    the command is a different object and does not print this message.
    """
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.exception.code == 1
    assert "Traceback" not in (result.stderr or "")
    assert "Traceback" not in (result.output or "")
    for needle in needles:
        assert needle in result.stderr


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _drive_args(workspace: dict) -> list[str]:
    return [
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
    ]


@pytest.mark.parametrize("via_env", [False, True])
def test_spy_robot_is_driven_only_through_the_contract(workspace, tmp_path, monkeypatch, via_env):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.delenv("SPY_MODE", raising=False)
    args = _drive_args(workspace)
    env = None
    if via_env:
        env = {"LIVINGPROOF_VERIFIER_ROBOT": "spy"}
    else:
        args += ["--robot", "spy"]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    import spy_robot

    # load_robot's isinstance(..., Robot) reads __class__. The verifier's own
    # accesses are exactly capabilities, then observe.
    assert [name for name in spy_robot.CALLS if name != "__class__"] == [
        "capabilities",
        "observe",
    ]
    assert set(spy_robot.CALLS) <= {"__class__", "capabilities", "observe"}
    assert spy_robot.CALLS.count("__class__") <= 1
    assert spy_robot.BUILT == 1
    assert "not wired yet" not in (result.stderr or "")
    runs = list(workspace["out"].glob("runs/*/run.json"))
    assert len(runs) == 1
    assert_conforms(workspace["out"])
    assert_conforms(runs[0].parent)


def test_unknown_robot_exits_1_and_writes_nothing(workspace, tmp_path):
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(
        *_drive_args(workspace),
        "--robot",
        "nope",
        "--result-file",
        str(result_file),
    )
    _assert_execution_failure(result, "nope", "Available robots:", "mock")
    assert not workspace["out"].exists()
    assert not result_file.exists()


def test_unknown_robot_env_leaves_output_unchanged(workspace, tmp_path):
    first = _run(*_drive_args(workspace))
    assert first.exit_code == 0, first.stderr
    before = _snapshot(workspace["out"])
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(
        *_drive_args(workspace),
        "--result-file",
        str(result_file),
        env={"LIVINGPROOF_VERIFIER_ROBOT": "nope"},
    )
    assert result.exit_code == 1
    assert "nope" in result.stderr
    assert "Available robots:" in result.stderr
    assert "mock" in result.stderr
    assert _snapshot(workspace["out"]) == before
    assert not result_file.exists()


@pytest.mark.parametrize(
    ("mode", "method"),
    [("raise-observe", "observe"), ("raise-capabilities", "capabilities")],
)
def test_raising_spy_exits_1_without_a_traceback(workspace, tmp_path, monkeypatch, mode, method):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.setenv("SPY_MODE", mode)
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(
        *_drive_args(workspace),
        "--robot",
        "spy",
        "--result-file",
        str(result_file),
    )
    _assert_execution_failure(result, "spy", f"{method}()")
    assert not workspace["out"].exists()
    assert not result_file.exists()


def test_bad_observation_exits_1_and_writes_nothing(workspace, tmp_path, monkeypatch):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.setenv("SPY_MODE", "bad-observe")
    result_file = tmp_path / "result.env"
    result = _run(
        *_drive_args(workspace),
        "--robot",
        "spy",
        "--result-file",
        str(result_file),
    )
    _assert_execution_failure(result, "spy", "observe()")
    assert not workspace["out"].exists()
    assert not result_file.exists()


def test_bad_capabilities_exit_1_and_writes_nothing(workspace, tmp_path, monkeypatch):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.setenv("SPY_MODE", "bad-capabilities")
    result_file = tmp_path / "result.env"
    result = _run(
        *_drive_args(workspace),
        "--robot",
        "spy",
        "--result-file",
        str(result_file),
    )
    _assert_execution_failure(result, "spy", "capabilities()")
    assert not workspace["out"].exists()
    assert not result_file.exists()


@pytest.mark.parametrize("via_env", [False, True])
def test_empty_robot_is_unset(workspace, tmp_path, monkeypatch, via_env):
    _register_spy(tmp_path / "spy", monkeypatch)
    import spy_robot

    spy_robot.CALLS.clear()
    spy_robot.BUILT = 0
    resolved: list[str] = []
    real = verifier_runner.load_robot

    def track(name: str):
        resolved.append(name)
        return real(name)

    monkeypatch.setattr("livingproof_verifier.runner.load_robot", track)
    args = _drive_args(workspace)
    env = None
    if via_env:
        env = {"LIVINGPROOF_VERIFIER_ROBOT": ""}
    else:
        args += ["--robot", ""]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    assert "not wired yet" not in (result.stderr or "")
    assert resolved == []
    assert spy_robot.BUILT == 0
    assert spy_robot.CALLS == []
    assert len(list(workspace["out"].glob("runs/*/run.json"))) == 1
