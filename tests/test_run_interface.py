# SPDX-License-Identifier: Apache-2.0
"""Behaviour tests for the `livingproof verifier run` interface."""

import hashlib
import inspect
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import ROLE_OBSERVATION, RunVerificationError, assert_conforms, verify_run
from livingproof_robot import load_robot
from mcap.reader import make_reader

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

    _descriptor(tmp_path / "from-config.json", "from-config", "iface_missing_module")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "iface"},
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
    options = [
        "--config",
        "--output",
        "--evaluator",
        "--scenario",
        "--robot",
        "--robot-timeout",
        "--sim",
        "--result-file",
    ]
    positions = [result.output.index(f"  {opt} ") for opt in options]
    assert positions == sorted(positions), "options are documented in interface order"
    for opt in options:
        assert f"LIVINGPROOF_VERIFIER_{opt[2:].upper().replace('-', '_')}" in result.output
    # Click wraps the option column, so the phrase can break across lines.
    assert "not wired yet" not in result.output
    assert "limits are resolved from the installed scenario spec" in " ".join(result.output.split())
    assert "load_robot" in result.output
    assert "load_sim" in result.output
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
    assert document["provenance"]["robot"]["name"] == "mock"
    verify_run(runs[0].parent)
    assert {artifact["role"] for artifact in document["artifacts"]} == {
        "evaluator-result",
        "evidence-manifest",
        ROLE_OBSERVATION,
        "file",  # observation/host-health.json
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
    run_dir, document = _one_run(workspace["out"])
    assert document["provenance"]["robot"]["name"] == "mock"
    verify_run(run_dir)
    assert_conforms(workspace["out"])
    assert_conforms(run_dir)


def test_robot_env_var_records_the_same_provenance_as_the_flag(workspace, tmp_path):
    """LIVINGPROOF_VERIFIER_ROBOT records the same robot provenance as --robot."""
    recorded = []
    for env, extra in (
        (None, ["--robot", "mock"]),
        ({"LIVINGPROOF_VERIFIER_ROBOT": "mock"}, []),
    ):
        out = tmp_path / ("env" if env else "flag")
        args = _drive_args(workspace)
        args[args.index(str(workspace["out"]))] = str(out)
        result = _run(*args, *extra, env=env)
        assert result.exit_code == 0, result.stderr
        run_dir, document = _one_run(out)
        verify_run(run_dir)
        assert_conforms(out)
        assert_conforms(run_dir)
        (artifact,) = _robot_artifacts(document)
        recorded.append((document["provenance"]["robot"], artifact["path"], artifact["sha256"]))
    assert recorded[0] == recorded[1]
    assert recorded[0][0]["name"] == "mock"


def test_flags_beat_env_vars(workspace, tmp_path):
    env_out = tmp_path / "env-out"
    env = {
        "LIVINGPROOF_VERIFIER_CONFIG": str(tmp_path / "missing.json"),
        "LIVINGPROOF_VERIFIER_OUTPUT": str(env_out),
        "LIVINGPROOF_VERIFIER_EVALUATOR": str(tmp_path / "from-config.json"),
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
        "--robot",
        "mock",
        "--result-file",
        str(flag_result),
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag"]
    assert not env_out.exists()
    assert "env-" not in result.stderr
    assert "env-robot" not in result.output
    assert _run_json(workspace["out"])["provenance"]["robot"]["name"] == "mock"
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
            if mode == "time-negative":
                return RobotObservation(time_s=-1.0, values={"standing": True})
            if mode == "time-inf":
                return RobotObservation(time_s=float("inf"), values={"standing": True})
            if mode == "time-nan":
                return RobotObservation(time_s=float("nan"), values={"standing": True})
            if mode == "time-huge":
                return RobotObservation(
                    time_s=2**64 / 1_000_000_000, values={"standing": True}
                )
            if mode == "values-nan":
                return RobotObservation(time_s=1.5, values={"actuator_targets": {"hip": float("nan")}})
            if mode == "values-inf":
                return RobotObservation(time_s=1.5, values={"actuator_targets": {"hip": float("inf")}})
            return RobotObservation(time_s=1.5, values={"standing": True})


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
    document = json.loads(runs[0].read_text(encoding="utf-8"))
    # The recorded name is the entry-point name the run resolved.
    assert document["provenance"]["robot"]["name"] == "spy"
    verify_run(runs[0].parent)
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
    _run_dir, document = _one_run(workspace["out"])
    assert "robot" not in document["provenance"]


@pytest.mark.parametrize(
    ("extra", "env"),
    [
        ([], None),
        (["--robot", ""], None),
        ([], {"LIVINGPROOF_VERIFIER_ROBOT": ""}),
    ],
    ids=["omitted", "empty-flag", "empty-env"],
)
def test_absent_or_empty_robot_records_no_provenance_robot(workspace, extra, env):
    result = _run(*_drive_args(workspace), *extra, env=env)
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    assert "robot" not in document["provenance"]
    verify_run(run_dir)
    assert_conforms(workspace["out"])
    assert_conforms(run_dir)


def _one_run(out: Path) -> tuple[Path, dict]:
    (run_json,) = out.glob("runs/*/run.json")
    return run_json.parent, json.loads(run_json.read_text(encoding="utf-8"))


def _trial_name(workspace: dict) -> str:
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    return config["trial"]["name"]


def _observation_artifacts(document: dict) -> list[dict]:
    return [artifact for artifact in document["artifacts"] if artifact["role"] == ROLE_OBSERVATION]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_observation_messages(path: Path):
    with path.open("rb") as handle:
        return list(make_reader(handle).iter_messages())


def _payload(message) -> dict:
    return json.loads(message.data)


@pytest.mark.parametrize("via_env", [False, True])
def test_robot_mock_lists_one_observation_artifact(workspace, via_env):
    args = _drive_args(workspace)
    env = None
    if via_env:
        env = {"LIVINGPROOF_VERIFIER_ROBOT": "mock"}
    else:
        args += ["--robot", "mock"]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    runs = list(workspace["out"].glob("runs/*/run.json"))
    assert len(runs) == 1
    run_dir, document = _one_run(workspace["out"])
    (artifact,) = _observation_artifacts(document)
    assert artifact["path"] == "observation/observations.mcap"
    assert artifact["producer"] == "verifier"
    assert artifact["media_type"] == "application/x-mcap"
    path = run_dir / artifact["path"]
    assert path.is_file()
    assert path.suffix == ".mcap"
    assert path.resolve().is_relative_to(run_dir.resolve())
    assert artifact["sha256"] == _sha256(path)
    assert [item.resolve() for item in run_dir.rglob("*.mcap")] == [path.resolve()]


def test_observation_mcap_contains_the_mock_observe_message(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    (artifact,) = _observation_artifacts(document)
    messages = _read_observation_messages(run_dir / artifact["path"])
    assert len(messages) >= 1
    _schema, channel, message = messages[0]
    observed = load_robot("mock").observe()
    assert _payload(message) == {"time_s": observed.time_s, "values": observed.values}
    assert channel.topic == "/robot/observation"
    stamped = round(observed.time_s * 1_000_000_000)
    assert message.log_time == stamped
    assert message.publish_time == stamped


def test_observation_mcap_matches_the_spy_observation(workspace, tmp_path, monkeypatch):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.delenv("SPY_MODE", raising=False)
    result = _run(*_drive_args(workspace), "--robot", "spy")
    assert result.exit_code == 0, result.stderr
    import spy_robot

    assert [name for name in spy_robot.CALLS if name != "__class__"] == [
        "capabilities",
        "observe",
    ]
    expected = spy_robot.SpyRobot().observe()
    run_dir, document = _one_run(workspace["out"])
    (artifact,) = _observation_artifacts(document)
    messages = _read_observation_messages(run_dir / artifact["path"])
    assert messages
    _schema, _channel, message = messages[0]
    assert _payload(message) == {"time_s": expected.time_s, "values": expected.values}
    # 1.5 seconds, not 1.5 nanoseconds and not 1 or 2.
    assert message.log_time == message.publish_time == 1_500_000_000


def test_observation_run_passes_verify_and_assert_conforms(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, _document = _one_run(workspace["out"])
    verify_run(run_dir)
    assert_conforms(run_dir)
    assert_conforms(workspace["out"])


def test_verify_fails_when_the_observation_mcap_is_deleted(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    verify_run(run_dir)
    (artifact,) = _observation_artifacts(document)
    (run_dir / artifact["path"]).unlink()
    with pytest.raises(RunVerificationError):
        verify_run(run_dir)


def test_verify_fails_when_an_observation_mcap_byte_is_flipped(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    verify_run(run_dir)
    (artifact,) = _observation_artifacts(document)
    path = run_dir / artifact["path"]
    data = bytearray(path.read_bytes())
    assert data
    data[0] ^= 0xFF
    path.write_bytes(data)
    with pytest.raises(RunVerificationError):
        verify_run(run_dir)


def test_verify_fails_when_the_listed_observation_sha256_is_altered(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    verify_run(run_dir)
    (artifact,) = _observation_artifacts(document)
    artifact["sha256"] = "0" * 64
    (run_dir / "run.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(RunVerificationError):
        verify_run(run_dir)


def _run_registered_spy(workspace, tmp_path):
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(
        *_drive_args(workspace),
        "--robot",
        "spy",
        "--result-file",
        str(result_file),
    )
    return result, result_file


def _assert_spy_failure_leaves_output_unchanged(workspace, tmp_path, monkeypatch, mode, *needles):
    """Exit 1, no traceback, output absent, then byte-identical if it already exists."""
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.setenv("SPY_MODE", mode)
    result, result_file = _run_registered_spy(workspace, tmp_path)
    _assert_execution_failure(result, *needles)
    assert not workspace["out"].exists()
    assert not result_file.exists()

    workspace["out"].mkdir()
    (workspace["out"] / "keep.txt").write_bytes(b"keep")
    before = _snapshot(workspace["out"])
    again, result_file = _run_registered_spy(workspace, tmp_path)
    _assert_execution_failure(again, *needles)
    assert _snapshot(workspace["out"]) == before
    assert not result_file.exists()


@pytest.mark.parametrize("mode", ["time-negative", "time-inf", "time-nan", "time-huge"])
def test_out_of_range_observation_time_exits_1_and_leaves_output_unchanged(
    workspace, tmp_path, monkeypatch, mode
):
    _assert_spy_failure_leaves_output_unchanged(
        workspace, tmp_path, monkeypatch, mode, "spy", "time_s"
    )


@pytest.mark.parametrize("mode", ["values-nan", "values-inf"])
def test_non_finite_observation_values_exit_1_and_leave_output_unchanged(
    workspace, tmp_path, monkeypatch, mode
):
    _assert_spy_failure_leaves_output_unchanged(
        workspace, tmp_path, monkeypatch, mode, "spy", "must be a finite number"
    )


@pytest.mark.parametrize("robot", [None, ""])
def test_no_robot_records_no_observation(workspace, robot):
    args = _drive_args(workspace)
    if robot is not None:
        args += ["--robot", robot]
    result = _run(*args)
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    assert "robot" not in document["provenance"]
    assert _observation_artifacts(document) == []
    assert list(run_dir.rglob("*.mcap")) == []


# --- Simulator (--sim) ---------------------------------------------------------------------

WORLD = {"id": "hallway-open", "version": "0.2.0"}

SPY_SIM = textwrap.dedent(
    """\
    import os

    from livingproof_sim import SimulationObservation

    EVENTS = []
    SETUP = []
    RUNS = []
    BUILT = 0


    class SpySimulator:
        def setup(self, config):
            EVENTS.append("setup")
            SETUP.append(config)
            if os.environ.get("SPY_SIM_MODE") == "raise-setup":
                raise RuntimeError("setup exploded")

        def run(self, trial):
            EVENTS.append("run")
            RUNS.append(trial)
            mode = os.environ.get("SPY_SIM_MODE", "")
            if mode == "media":
                media = SETUP[-1]["media_dir"]
                with open(os.path.join(media, "clip.webm"), "wb") as handle:
                    handle.write(b"spy-video")
                with open(os.path.join(media, "notes.txt"), "w") as handle:
                    handle.write("spy notes")
            if mode in ("raise-run", "raise-run-and-stop"):
                raise RuntimeError("run exploded")
            if mode == "interrupt-run-and-stop":
                raise KeyboardInterrupt
            if mode == "bad-run":
                return {"step": 0}
            if mode == "bad-item":
                return [{"step": 0, "time_s": 0.0, "values": {}}]
            return [
                SimulationObservation(step=0, time_s=0.5, values={"spy": True}),
                SimulationObservation(step=1, time_s=1.0, values={"spy": "done"}),
                SimulationObservation(step=2, time_s=1.5, values={}),
            ]

        def stop(self):
            EVENTS.append("stop")
            mode = os.environ.get("SPY_SIM_MODE", "")
            if mode in ("raise-stop", "raise-run-and-stop", "interrupt-run-and-stop"):
                raise RuntimeError("stop exploded")


    def build():
        global BUILT
        BUILT += 1
        return SpySimulator()
    """
)


def _register_spy_sim(directory: Path, monkeypatch: pytest.MonkeyPatch):
    """Install a spy simulator through real entry-point metadata on ``sys.path``."""
    directory.mkdir(parents=True, exist_ok=True)
    dist = directory / "spy_sim-0.0.7.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: spy-sim\nVersion: 0.0.7\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text(
        "[livingproof.sims]\nspy = spy_sim:build\n", encoding="utf-8"
    )
    (directory / "spy_sim.py").write_text(SPY_SIM, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop("spy_sim", None)
    monkeypatch.delenv("SPY_SIM_MODE", raising=False)
    import spy_sim

    return spy_sim


def _with_world(workspace: dict, world=WORLD) -> dict:
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    config["trial"]["world"] = world
    Path(workspace["config"]).write_text(json.dumps(config), encoding="utf-8")
    return workspace


def _sim_artifacts(document: dict) -> list[dict]:
    return [
        artifact
        for artifact in _observation_artifacts(document)
        if artifact["path"].endswith("/sim-observations.mcap")
    ]


def _robot_artifacts(document: dict) -> list[dict]:
    return [
        artifact
        for artifact in _observation_artifacts(document)
        if artifact["path"].endswith("/observations.mcap")
        and not artifact["path"].endswith("/sim-observations.mcap")
    ]


def test_sim_option_keeps_its_name_and_envvar():
    sim = next(param for param in run_command.params if "--sim" in param.opts)
    assert sim.name == "sim"
    assert list(sim.opts) == ["--sim"]
    assert sim.envvar == "LIVINGPROOF_VERIFIER_SIM"
    assert not sim.required


def test_robot_mock_with_sim_mock_records_simulator_and_both_mcaps(workspace):
    from importlib.metadata import version as dist_version

    from livingproof_sim import describe_sim

    _with_world(workspace)
    result = _run(*_drive_args(workspace), "--robot", "mock", "--sim", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    info = describe_sim("mock")
    assert document["provenance"]["simulator"] == {
        "name": "mock",
        "distribution": "livingproof-sim",
        "version": dist_version("livingproof-sim"),
        "entry_point": info.entry_point,
    }
    (sim_artifact,) = _sim_artifacts(document)
    assert sim_artifact["path"] == "observation/sim-observations.mcap"
    assert sim_artifact["producer"] == "verifier"
    assert sim_artifact["media_type"] == "application/x-mcap"
    assert sim_artifact["sha256"] == _sha256(run_dir / sim_artifact["path"])
    (robot_artifact,) = _robot_artifacts(document)
    assert robot_artifact["path"] == "observation/observations.mcap"
    assert len(_observation_artifacts(document)) == 2
    verify_run(run_dir)
    assert_conforms(workspace["out"])
    assert_conforms(run_dir)


def test_sim_mcap_has_one_message_per_mock_observation_with_the_world(workspace):
    from livingproof_sim import FakeSimulator

    _with_world(workspace)
    result = _run(*_drive_args(workspace), "--sim", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    (artifact,) = _sim_artifacts(document)
    messages = _read_observation_messages(run_dir / artifact["path"])
    from livingproof_worlds import load_world, world_sha256

    resolved_world = {
        "spec": load_world(WORLD["id"], WORLD["version"]),
        "sha256": world_sha256(WORLD["id"], WORLD["version"]),
        **WORLD,
    }
    expected_sim = FakeSimulator()
    # The full setup config livingproof-sim 2.0 and later require, as the verifier passes it.
    expected_sim.setup({"trial": _trial_name(workspace), "world": resolved_world, "robot": None})
    expected = expected_sim.run({"name": _trial_name(workspace)})
    assert len(expected) == 2
    assert [_payload(message) for _schema, _channel, message in messages] == [
        {"step": item.step, "time_s": item.time_s, "values": item.values} for item in expected
    ]
    assert _payload(messages[0][2])["values"]["world"] == resolved_world
    for (schema, channel, message), item in zip(messages, expected, strict=True):
        assert channel.topic == "/sim/observation"
        assert schema.name == "livingproof.SimulationObservation"
        assert message.log_time == round(item.time_s * 1_000_000_000)
        assert message.publish_time == message.log_time


@pytest.mark.parametrize("via_env", [False, True])
def test_sim_alone_works_without_a_robot(workspace, via_env):
    args = _drive_args(workspace)
    env = {"LIVINGPROOF_VERIFIER_SIM": "mock"} if via_env else None
    if not via_env:
        args += ["--sim", "mock"]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    assert document["provenance"]["simulator"]["name"] == "mock"
    assert "robot" not in document["provenance"]
    assert len(_sim_artifacts(document)) == 1
    assert _robot_artifacts(document) == []
    messages = _read_observation_messages(run_dir / _sim_artifacts(document)[0]["path"])
    assert _payload(messages[0][2])["values"]["world"] is None
    verify_run(run_dir)


def test_robot_alone_writes_no_simulator(workspace):
    result = _run(*_drive_args(workspace), "--robot", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    assert "simulator" not in document["provenance"]
    assert document["provenance"]["robot"]["name"] == "mock"
    assert _sim_artifacts(document) == []
    assert not list(run_dir.rglob("sim-observations.mcap"))
    assert len(_robot_artifacts(document)) == 1


def test_no_sim_leaves_the_run_unchanged(workspace, monkeypatch):
    loaded: list[str] = []
    monkeypatch.setattr(
        "livingproof_verifier.runner.load_sim", lambda name: loaded.append(name) or None
    )
    result = _run(*_drive_args(workspace))
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    assert loaded == []
    assert "simulator" not in document["provenance"]
    assert {artifact["role"] for artifact in document["artifacts"]} == {
        "evaluator-result",
        "evidence-manifest",
        "file",  # observation/host-health.json
    }
    assert not list(run_dir.rglob("*.mcap"))


@pytest.mark.parametrize("via_env", [False, True])
def test_empty_sim_is_unset(workspace, tmp_path, monkeypatch, via_env):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    loaded: list[str] = []
    real = verifier_runner.load_sim

    def track(name):
        loaded.append(name)
        return real(name)

    monkeypatch.setattr("livingproof_verifier.runner.load_sim", track)
    args = _drive_args(workspace)
    env = {"LIVINGPROOF_VERIFIER_SIM": ""} if via_env else None
    if not via_env:
        args += ["--sim", ""]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    _run_dir, document = _one_run(workspace["out"])
    assert loaded == []
    assert spy.BUILT == 0
    assert "simulator" not in document["provenance"]
    assert _sim_artifacts(document) == []


def test_sim_env_var_gives_the_same_run_as_the_flag(workspace, tmp_path):
    _with_world(workspace)
    docs = []
    for name, env, extra in (
        ("flag", None, ["--sim", "mock"]),
        ("env", {"LIVINGPROOF_VERIFIER_SIM": "mock"}, []),
    ):
        out = tmp_path / name
        args = _drive_args(workspace)
        args[args.index(str(workspace["out"]))] = str(out)
        result = _run(*args, *extra, env=env)
        assert result.exit_code == 0, result.stderr
        _run_dir, document = _one_run(out)
        (artifact,) = _sim_artifacts(document)
        docs.append((document["provenance"]["simulator"], artifact["path"], artifact["sha256"]))
    assert docs[0] == docs[1]


def test_sim_flag_beats_its_env_var(workspace, tmp_path, monkeypatch):
    _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy", env={"LIVINGPROOF_VERIFIER_SIM": "mock"})
    assert result.exit_code == 0, result.stderr
    assert _one_run(workspace["out"])[1]["provenance"]["simulator"]["name"] == "spy"


@pytest.mark.parametrize("with_robot", [True, False])
def test_spy_sim_is_delegated_to_in_order(workspace, tmp_path, monkeypatch, with_robot):
    _with_world(workspace)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    args = [*_drive_args(workspace), "--sim", "spy"]
    if with_robot:
        _register_spy(tmp_path / "spy", monkeypatch)
        monkeypatch.delenv("SPY_MODE", raising=False)
        import spy_robot

        original = spy_robot.SpyRobot.observe

        def observe(self):
            spy.EVENTS.append("observe")
            return original(self)

        monkeypatch.setattr(spy_robot.SpyRobot, "observe", observe)
        args += ["--robot", "spy"]
    result = _run(*args)
    assert result.exit_code == 0, result.stderr
    trial = _trial_name(workspace)
    assert spy.BUILT == 1
    from livingproof_worlds import load_world, world_sha256

    resolved_world = {
        "spec": load_world(WORLD["id"], WORLD["version"]),
        "sha256": world_sha256(WORLD["id"], WORLD["version"]),
        **WORLD,
    }
    assert _without_media_dir(spy.SETUP) == [
        {"trial": trial, "world": resolved_world, "robot": "spy" if with_robot else None}
    ]
    assert spy.RUNS == [{"name": trial}]
    expected = ["setup", "observe", "run", "stop"] if with_robot else ["setup", "run", "stop"]
    assert spy.EVENTS == expected
    if with_robot:
        # The robot is driven only through its own contract: it never sees the simulator.
        assert [n for n in spy_robot.CALLS if n != "__class__"] == ["capabilities", "observe"]
    run_dir, document = _one_run(workspace["out"])
    assert document["provenance"]["simulator"] == {
        "name": "spy",
        "distribution": "spy-sim",
        "version": "0.0.7",
        "entry_point": "spy_sim:build",
    }
    (artifact,) = _sim_artifacts(document)
    messages = _read_observation_messages(run_dir / artifact["path"])
    assert [_payload(m)["step"] for _s, _c, m in messages] == [0, 1, 2]
    verify_run(run_dir)


def _without_media_dir(setups: list[dict]) -> list[dict]:
    """The setup configs without the default-on media_dir, checked to be a fresh directory."""
    for config in setups:
        assert Path(config["media_dir"]).name.startswith("livingproof-verifier-media-")
    return [{k: v for k, v in config.items() if k != "media_dir"} for config in setups]


def _media_artifacts(document: dict) -> dict[str, tuple[str, str]]:
    return {
        a["path"]: (a["role"], a["sha256"])
        for a in document["artifacts"]
        if a["role"] == "video" or "/video/" in a["path"] or "/media/" in a["path"]
    }


def test_media_is_on_by_default_and_what_the_sim_writes_is_recorded(
    workspace, tmp_path, monkeypatch
):
    _with_world(workspace)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "media")
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    (setup,) = spy.SETUP
    # media_dir is a setup key of livingproof-sim 2.0.0, the floor: the config validates.
    from livingproof_sim import validate_setup

    validate_setup(setup)
    media_dir = Path(setup["media_dir"])
    assert media_dir.name.startswith("livingproof-verifier-media-")
    assert not media_dir.exists()  # the verifier's own scratch is removed after recording
    run_dir, document = _one_run(workspace["out"])
    trial = _trial_name(workspace)
    assert _media_artifacts(document) == {
        "video/clip.webm": ("video", hashlib.sha256(b"spy-video").hexdigest()),
    }
    assert (run_dir / "video/clip.webm").read_bytes() == b"spy-video"
    notices = [line for line in result.stderr.splitlines() if "media not recorded" in line]
    assert notices == [
        f"livingproof-verifier: trial {trial!r} media not recorded (not video/*): notes.txt"
    ]
    # The path is livingproof-results' own default layout for a trial video.
    from livingproof_results.run import default_layout

    assert default_layout("clip.webm", "video") == "video/clip.webm"
    verify_run(run_dir)


@pytest.mark.parametrize("via_env", [False, True])
def test_no_media_passes_no_media_dir_and_records_no_media(
    workspace, tmp_path, monkeypatch, via_env
):
    _with_world(workspace)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    args = [*_drive_args(workspace), "--sim", "spy"]
    env = {"LIVINGPROOF_VERIFIER_MEDIA": "false"} if via_env else None
    if not via_env:
        args.append("--no-media")
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    from livingproof_worlds import load_world, world_sha256

    resolved_world = {
        "spec": load_world(WORLD["id"], WORLD["version"]),
        "sha256": world_sha256(WORLD["id"], WORLD["version"]),
        **WORLD,
    }
    assert spy.SETUP == [{"trial": _trial_name(workspace), "world": resolved_world, "robot": None}]
    _run_dir, document = _one_run(workspace["out"])
    assert _media_artifacts(document) == {}


def test_configured_media_dir_reaches_sim_setup_and_only_new_files_are_recorded(
    workspace, tmp_path, monkeypatch
):
    _with_world(workspace)
    media = Path(workspace["config"]).parent / "media"
    media.mkdir()
    (media / "media.json").write_text("{}", encoding="utf-8")
    # A video from an earlier trial with the same bytes the spy writes: the rewrite still counts.
    (media / "clip.webm").write_bytes(b"spy-video")
    os.utime(media / "clip.webm", ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    config["trial"]["media_dir"] = "media"
    Path(workspace["config"]).write_text(json.dumps(config), encoding="utf-8")
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "media")
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    from livingproof_worlds import load_world, world_sha256

    resolved_world = {
        "spec": load_world(WORLD["id"], WORLD["version"]),
        "sha256": world_sha256(WORLD["id"], WORLD["version"]),
        **WORLD,
    }
    assert spy.SETUP == [
        {
            "trial": _trial_name(workspace),
            "world": resolved_world,
            "robot": None,
            "media_dir": str(media.resolve()),
        }
    ]
    _run_dir, document = _one_run(workspace["out"])
    assert sorted(_media_artifacts(document)) == [
        "video/clip.webm",
    ]
    assert (media / "clip.webm").read_bytes() == b"spy-video"


def test_failing_sim_setup_exits_1_stops_it_and_leaves_output_untouched(
    workspace, tmp_path, monkeypatch
):
    # setup() failing means the trial never started, so nothing is recorded.
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    first = _run(*_drive_args(workspace))
    assert first.exit_code == 0, first.stderr
    before = _snapshot(workspace["out"])
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    monkeypatch.setenv("SPY_SIM_MODE", "raise-setup")
    result = _run(*_drive_args(workspace), "--sim", "spy", "--result-file", str(result_file))
    _assert_execution_failure(result, "'spy'", "setup() failed", "setup exploded")
    assert spy.EVENTS == ["setup", "stop"]
    assert _snapshot(workspace["out"]) == before
    assert not result_file.exists()


def _assert_open_loop_error_recorded(out: Path, before: set[Path], *needles: str) -> Path:
    """The started open-loop trial failed, and its new run folder records it as ERROR.

    run.json has verdict INCONCLUSIVE and no evaluator; the recorded manifest has
    ``trial.outcome`` ERROR with ``trial.sha256`` of the trial file, which has no ``end``;
    ``stop.json`` is livingproof-sim's ``execution-error`` record with no control ticks.
    """
    (run_json,) = set(out.glob("runs/*/run.json")) - before
    verify_run(run_json.parent)
    assert_conforms(out)
    document = json.loads(run_json.read_text(encoding="utf-8"))
    assert document["verdict"] == "INCONCLUSIVE"
    assert document["evaluators"] == []
    (manifest,) = [a for a in document["artifacts"] if a["role"] == "evidence-manifest"]
    manifest_path = run_json.parent / manifest["path"]
    trial = json.loads(manifest_path.read_text(encoding="utf-8"))["trial"]
    assert trial["name"] == document["trial"]["name"]
    assert trial["path"] == f"trials/{trial['name']}/trial.json"
    assert trial["outcome"] == "ERROR"
    trial_file = manifest_path.parent / trial["path"]
    assert trial["sha256"] == hashlib.sha256(trial_file.read_bytes()).hexdigest()
    assert isinstance(json.loads(trial_file.read_text(encoding="utf-8")), list)
    (stop,) = [a for a in document["artifacts"] if a["role"] == "stop-record"]
    record = json.loads((run_json.parent / stop["path"]).read_text(encoding="utf-8"))
    assert set(record) == {"outcome", "planned_steps", "control_calls", "end", "error"}
    assert record["outcome"] == "execution-error"
    assert (record["planned_steps"], record["control_calls"], record["end"]) == (0, 0, None)
    for needle in needles:
        assert needle in record["error"], record["error"]
    return run_json


@pytest.mark.parametrize(
    ("mode", "needles", "events"),
    [
        ("raise-run", ["run() failed", "run exploded"], ["setup", "run", "stop"]),
        ("bad-run", ["did not return a list of SimulationObservation"], ["setup", "run", "stop"]),
        ("bad-item", ["did not return a list of SimulationObservation"], ["setup", "run", "stop"]),
        ("raise-stop", ["stop() failed", "stop exploded"], ["setup", "run", "stop"]),
        (
            "raise-run-and-stop",
            ["run() failed", "run exploded", "stop() then also failed"],
            ["setup", "run", "stop"],
        ),
    ],
)
def test_failing_open_loop_sim_exits_1_stops_it_and_records_error(
    workspace, tmp_path, monkeypatch, mode, needles, events
):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    first = _run(*_drive_args(workspace))
    assert first.exit_code == 0, first.stderr
    before = set(workspace["out"].glob("runs/*/run.json"))
    first_run = _snapshot(next(iter(before)).parent)
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    monkeypatch.setenv("SPY_SIM_MODE", mode)
    result = _run(*_drive_args(workspace), "--sim", "spy", "--result-file", str(result_file))
    _assert_execution_failure(result, "'spy'", *needles)
    assert spy.EVENTS == events
    run_json = _assert_open_loop_error_recorded(workspace["out"], before, *needles)
    assert result.stderr.endswith(f"The trial is recorded as ERROR in {run_json}.\n")
    # The earlier run is untouched, and no --result-file is written for a failed run.
    assert _snapshot(next(iter(before)).parent) == first_run
    assert not result_file.exists()


def test_sim_is_stopped_when_the_robot_drive_raises(workspace, tmp_path, monkeypatch):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.setenv("SPY_MODE", "raise-observe")
    result = _run(*_drive_args(workspace), "--robot", "spy", "--sim", "spy")
    _assert_execution_failure(result, "observe() failed")
    assert spy.EVENTS == ["setup", "stop"]
    assert not workspace["out"].exists()


@pytest.mark.parametrize("via_env", [False, True])
def test_unknown_sim_exits_1_lists_simulators_and_writes_nothing(workspace, tmp_path, via_env):
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    args = [*_drive_args(workspace), "--result-file", str(result_file)]
    env = {"LIVINGPROOF_VERIFIER_SIM": "nope"} if via_env else None
    if not via_env:
        args += ["--sim", "nope"]
    result = _run(*args, env=env)
    _assert_execution_failure(result, "simulator 'nope'", "Available simulators:", "mock")
    assert not workspace["out"].exists()
    assert not result_file.exists()


def test_unknown_sim_resolves_before_the_robot_is_driven(workspace, tmp_path, monkeypatch):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.delenv("SPY_MODE", raising=False)
    import spy_robot

    result = _run(*_drive_args(workspace), "--robot", "spy", "--sim", "nope")
    _assert_execution_failure(result, "simulator 'nope'")
    assert [n for n in spy_robot.CALLS if n != "__class__"] == []
    assert not workspace["out"].exists()


@pytest.mark.parametrize(
    "world",
    [
        "flat",
        [],
        {"id": "w"},
        {"version": "1"},
        {"id": "", "version": "1"},
        {"id": "w", "version": ""},
        {"id": 1, "version": "1"},
        {"id": "w", "version": "1", "extra": True},
    ],
)
def test_invalid_trial_world_exits_1_before_the_sim_is_set_up(
    workspace, tmp_path, monkeypatch, world
):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    _with_world(workspace, world)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "simulator 'spy'", "trial.world")
    assert spy.EVENTS == []
    assert not workspace["out"].exists()


# Pretty-printed on purpose: the digest is of these bytes, not of a re-encoding.
WORLD_DOCUMENT = (
    b"{\n"
    b'  "id": "hallway-open",\n'
    b'  "content_version": "0.1.0",\n'
    b'  "note": "brought-by-someone-else"\n'
    b"}\n"
)
WORLD_DOCUMENT_RELATIVE = "worlds/hallway-open.json"


def _plant_world_document(workspace: dict, raw: bytes = WORLD_DOCUMENT) -> bytes:
    """Write ``raw`` beside the config and point ``trial.world.document`` at it."""
    path = Path(workspace["config"]).parent / WORLD_DOCUMENT_RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _document_world(**extra: str) -> dict:
    return {"document": WORLD_DOCUMENT_RELATIVE, **extra}


def _refuse_network(monkeypatch: pytest.MonkeyPatch) -> list:
    """Record any ``urlopen`` and fail the call. A world must not be fetched."""
    calls: list = []

    def urlopen(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("world fetch")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return calls


@pytest.mark.parametrize("absolute", [False, True])
def test_world_document_reaches_the_simulator_as_spec_and_file_sha256(
    workspace, tmp_path, monkeypatch, absolute
):
    raw = _plant_world_document(workspace)
    parsed = json.loads(raw)
    file_digest = hashlib.sha256(raw).hexdigest()
    assert file_digest != hashlib.sha256(json.dumps(parsed).encode()).hexdigest()
    document = (
        str(Path(workspace["config"]).parent / WORLD_DOCUMENT_RELATIVE)
        if absolute
        else WORLD_DOCUMENT_RELATIVE
    )
    _with_world(workspace, {"document": document})
    calls = _refuse_network(monkeypatch)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    assert calls == []
    (setup,) = spy.SETUP
    assert setup["world"] == {"spec": parsed, "sha256": file_digest}
    assert setup["world"]["spec"]["note"] == "brought-by-someone-else"
    assert set(setup["world"]) == {"spec", "sha256"}
    run_dir, _document = _one_run(workspace["out"])
    verify_run(run_dir)


def test_a_foreign_world_document_is_passed_through_without_substitution(
    workspace, tmp_path, monkeypatch
):
    raw = (
        b'{"id": "other-room", "content_version": "1.0.0", "supplier": "other-lab",'
        b' "layout": {"kind": "room"}}\n'
    )
    _plant_world_document(workspace, raw)
    _with_world(workspace, _document_world())
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    assert spy.SETUP[0]["world"] == {
        "spec": json.loads(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"id": "hallway-open"},
        {"version": "0.1.0"},
        {"id": "hallway-open", "version": "0.1.0"},
    ],
)
def test_id_and_version_are_forwarded_only_when_the_configuration_names_them(
    workspace, tmp_path, monkeypatch, extra
):
    raw = _plant_world_document(workspace)
    _with_world(workspace, _document_world(**extra))
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    world = spy.SETUP[0]["world"]
    assert world["spec"] == json.loads(raw)
    assert world["sha256"] == hashlib.sha256(raw).hexdigest()
    assert set(world) == {"spec", "sha256", *extra}
    for key, value in extra.items():
        assert world[key] == value


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"id": "not-this-world"}, "id 'not-this-world'"),
        ({"version": "9.9.9"}, "content_version '0.1.0'"),
        ({"id": "hallway-open", "version": "9.9.9"}, "version '9.9.9'"),
        ({"id": "not-this-world", "version": "0.1.0"}, "id 'not-this-world'"),
    ],
)
def test_a_mismatched_world_id_or_version_is_an_execution_error(
    workspace, tmp_path, monkeypatch, extra, needle
):
    _plant_world_document(workspace)
    _with_world(workspace, _document_world(**extra))
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "simulator 'spy'", "trial.world", needle)
    assert spy.EVENTS == []
    assert spy.SETUP == []
    assert not workspace["out"].exists()


def test_a_named_id_the_document_does_not_carry_is_an_execution_error(
    workspace, tmp_path, monkeypatch
):
    _plant_world_document(
        workspace, b'{"id": "other-room", "content_version": "1.0.0", "supplier": "other-lab"}\n'
    )
    _with_world(workspace, _document_world(id="hallway-open"))
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "id 'hallway-open'", "'other-room'")
    assert spy.EVENTS == []
    assert not workspace["out"].exists()


def test_mock_receives_a_configured_world_document_as_spec_and_sha256(workspace, monkeypatch):
    raw = _plant_world_document(workspace)
    _with_world(workspace, _document_world())
    calls = _refuse_network(monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "mock")
    assert result.exit_code == 0, result.stderr
    assert calls == []
    run_dir, document = _one_run(workspace["out"])
    (artifact,) = _sim_artifacts(document)
    (message,) = _read_observation_messages(run_dir / artifact["path"])[:1]
    assert _payload(message[2])["values"]["world"] == {
        "spec": json.loads(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_an_id_and_version_world_resolves_without_local_or_network_fetch(
    workspace, tmp_path, monkeypatch
):
    from livingproof_worlds import load_world, world_sha256

    config_dir = Path(workspace["config"]).parent
    marker = b'{"looked-up": true, "id": "hallway-open", "content_version": "9.9.9"}\n'
    catalog = config_dir / "catalog"
    for directory in (catalog, config_dir):
        for relative in (
            "hallway-open.json",
            "hallway-open/world.json",
            "worlds/hallway-open.json",
        ):
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(marker)
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    config["trial"]["world"] = {"id": "hallway-open", "version": "0.1.0"}
    config["trial"]["worlds_root"] = "catalog"
    Path(workspace["config"]).write_text(json.dumps(config), encoding="utf-8")
    calls = _refuse_network(monkeypatch)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    assert calls == []
    assert spy.SETUP[0]["world"] == {
        "spec": load_world("hallway-open", "0.1.0"),
        "sha256": world_sha256("hallway-open", "0.1.0"),
        "id": "hallway-open",
        "version": "0.1.0",
    }
    assert "looked-up" not in json.dumps(spy.SETUP)


def test_unknown_id_and_version_world_fails_even_with_worlds_root(workspace, tmp_path, monkeypatch):
    config_dir = Path(workspace["config"]).parent
    marker = b'{"looked-up": true, "id": "unknown-world", "content_version": "9.9.9"}\n'
    catalog = config_dir / "catalog"
    for directory in (catalog, config_dir):
        for relative in (
            "unknown-world.json",
            "unknown-world/world.json",
            "worlds/unknown-world.json",
        ):
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(marker)
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    config["trial"]["world"] = {"id": "unknown-world", "version": "9.9.9"}
    config["trial"]["worlds_root"] = "catalog"
    Path(workspace["config"]).write_text(json.dumps(config), encoding="utf-8")
    calls = _refuse_network(monkeypatch)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 1
    assert calls == []
    assert spy.SETUP == []
    assert "unknown world unknown-world@9.9.9" in result.stderr


def test_a_world_document_url_is_not_fetched(workspace, tmp_path, monkeypatch):
    calls = _refuse_network(monkeypatch)
    _with_world(workspace, {"document": "https://example.invalid/hallway-open.json"})
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "world document not found", "example.invalid")
    assert calls == []
    assert spy.EVENTS == []
    assert not workspace["out"].exists()


@pytest.mark.parametrize(
    ("world", "needle"),
    [
        ({"document": "missing-world.json"}, "world document not found"),
        ({"document": "worlds"}, "world document not found"),
        ({"document": WORLD_DOCUMENT_RELATIVE, "sha256": "ab"}, "trial.world"),
        ({"document": {"id": "inline"}}, "'document' must be a non-empty path string"),
        ({"document": ""}, "'document' must be a non-empty path string"),
        ({"document": WORLD_DOCUMENT_RELATIVE, "content_version": "0.1.0"}, "trial.world"),
        ({"document": WORLD_DOCUMENT_RELATIVE, "id": ""}, "'id' must be a non-empty string"),
        (
            {"document": WORLD_DOCUMENT_RELATIVE, "version": 1},
            "'version' must be a non-empty string",
        ),
    ],
)
def test_a_bad_world_document_exits_1_before_the_simulator_is_set_up(
    workspace, tmp_path, monkeypatch, world, needle
):
    _plant_world_document(workspace)
    worlds = Path(workspace["config"]).parent / "worlds"
    worlds.mkdir(parents=True, exist_ok=True)
    if world.get("document") == WORLD_DOCUMENT_RELATIVE:
        (worlds / "not-json.json").write_text("{", encoding="utf-8")
    _with_world(workspace, world)
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "simulator 'spy'", needle)
    assert spy.EVENTS == []
    assert spy.SETUP == []
    assert not workspace["out"].exists()


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        (b"{", "invalid JSON"),
        (b"[1, 2]", "JSON object"),
        (b"\xff", "not UTF-8"),
        (b'"just-a-string"', "JSON object"),
    ],
)
def test_an_unreadable_world_document_exits_1_before_the_simulator_is_set_up(
    workspace, tmp_path, monkeypatch, raw, needle
):
    _plant_world_document(workspace, raw)
    _with_world(workspace, _document_world())
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "simulator 'spy'", "trial.world", needle)
    assert spy.EVENTS == []
    assert not workspace["out"].exists()


INVALID_TRIAL_NAMES = ["../evil", "..", ".", "a/b", "a\\b"]


def _with_trial_name(workspace: dict, name: str) -> dict:
    config = json.loads(Path(workspace["config"]).read_text(encoding="utf-8"))
    config["trial"]["name"] = name
    Path(workspace["config"]).write_text(json.dumps(config), encoding="utf-8")
    return workspace


@pytest.mark.parametrize("name", INVALID_TRIAL_NAMES)
def test_invalid_trial_name_never_reaches_the_simulator(workspace, tmp_path, monkeypatch, name):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    _with_trial_name(workspace, name)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result)
    assert spy.EVENTS == []
    assert spy.SETUP == []
    assert not workspace["out"].exists()


@pytest.mark.parametrize("name", INVALID_TRIAL_NAMES)
def test_invalid_trial_name_exits_1_before_the_robot_runs(workspace, tmp_path, monkeypatch, name):
    _register_spy(tmp_path / "spy", monkeypatch)
    monkeypatch.delenv("SPY_MODE", raising=False)
    import spy_robot

    _with_trial_name(workspace, name)
    result_file = tmp_path / "result.env"
    result_file.write_text("verdict=PASS\n", encoding="utf-8")
    result = _run(*_drive_args(workspace), "--robot", "spy", "--result-file", str(result_file))
    _assert_execution_failure(result)
    assert [n for n in spy_robot.CALLS if n != "__class__"] == []
    assert not workspace["out"].exists()
    assert not result_file.exists()


@pytest.mark.parametrize("name", ["trial-1", "Trial With Spaces", "v1.2", "..x", "\u00e9t\u00e9"])
def test_valid_trial_name_still_reaches_setup_and_runs(workspace, tmp_path, monkeypatch, name):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    _with_trial_name(workspace, name)
    result = _run(*_drive_args(workspace), "--sim", "spy")
    assert result.exit_code == 0, result.stderr
    assert _without_media_dir(spy.SETUP) == [{"trial": name, "world": None, "robot": None}]
    assert spy.EVENTS == ["setup", "run", "stop"]
    run_dir, document = _one_run(workspace["out"])
    assert document["trial"]["name"] == name
    (artifact,) = _sim_artifacts(document)
    assert artifact["path"] == "observation/sim-observations.mcap"
    verify_run(run_dir)


def test_trial_world_is_ignored_without_sim(workspace):
    _with_world(workspace, "not-checked-without-a-simulator")
    result = _run(*_drive_args(workspace))
    assert result.exit_code == 0, result.stderr


def test_bad_sim_observation_time_exits_1(workspace, tmp_path, monkeypatch):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    from livingproof_sim import SimulationObservation

    monkeypatch.setattr(
        spy.SpySimulator,
        "run",
        lambda self, trial: [SimulationObservation(step=0, time_s=-1.0, values={})],
    )
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result, "simulator 'spy'", "time_s must be >= 0")
    assert not workspace["out"].exists()


def test_recorded_simulator_is_enforced_by_the_results_schema(workspace):
    from livingproof_results import load_schema

    simulator = load_schema()["properties"]["provenance"]["properties"]["simulator"]
    assert simulator["required"] == ["name"]
    result = _run(*_drive_args(workspace), "--sim", "mock")
    assert result.exit_code == 0, result.stderr
    run_dir, document = _one_run(workspace["out"])
    verify_run(run_dir)
    document["provenance"]["simulator"]["name"] = "Not A Name"
    (run_dir / "run.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(RunVerificationError):
        verify_run(run_dir)


def test_readme_and_help_document_sim():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    help_text = _runner().invoke(verify, ["run", "--help"]).output
    index = (Path(__file__).resolve().parents[1] / "docs" / "index.md").read_text(encoding="utf-8")
    for needle in (
        "--sim",
        "LIVINGPROOF_VERIFIER_SIM",
        "trial.world",
        "sim-observations.mcap",
        "provenance.simulator",
    ):
        assert needle in readme, needle
        assert needle in help_text, needle
    assert "no simulator is involved" not in readme.lower()
    for text in (readme, help_text, index):
        for needle in ("document", "sha256", "content_version", "download"):
            assert needle in text, needle
    assert "does not open or interpret world files" not in readme


def test_run_and_stop_failures_are_joined_with_a_separator(workspace, tmp_path, monkeypatch):
    _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "raise-run-and-stop")
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result)
    (run_json,) = workspace["out"].glob("runs/*/run.json")
    assert result.stderr == (
        "Error: Simulator 'spy' run() failed: run exploded; "
        "simulator 'spy' stop() then also failed: stop exploded. "
        f"The trial is recorded as ERROR in {run_json}.\n"
    )


def test_interrupt_then_failing_stop_has_a_non_empty_lead(workspace, tmp_path, monkeypatch):
    spy = _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "interrupt-run-and-stop")
    result = _run(*_drive_args(workspace), "--sim", "spy")
    _assert_execution_failure(result)
    assert spy.EVENTS == ["setup", "run", "stop"]
    assert result.stderr == (
        "Error: Simulator 'spy' was interrupted (KeyboardInterrupt); "
        "simulator 'spy' stop() then also failed: stop exploded\n"
    )
    assert "  " not in result.stderr
    assert not workspace["out"].exists()


def test_help_epilog_has_no_stray_blank_lines():
    output = _runner().invoke(verify, ["run", "--help"]).output
    lines = output.splitlines()
    # Click consumes one \b marker per paragraph; a doubled one is printed as a literal
    # backspace on its own indented line.
    assert "\b" not in output
    assert [n for n, line in enumerate(lines) if line and not line.strip(" \b")] == []
    # Paragraphs are separated by exactly one empty line.
    assert "\n\n\n" not in output


@pytest.mark.parametrize("via_env", [False, True])
def test_github_output_writes_run_json_run_id_and_verdict(workspace, tmp_path, via_env):
    github_output = tmp_path / "nested" / "github-output.txt"
    args = _drive_args(workspace)
    env = None
    if via_env:
        env = {"GITHUB_OUTPUT": str(github_output)}
    else:
        args += ["--github-output", str(github_output)]
    result = _run(*args, env=env)
    assert result.exit_code == 0, result.stderr
    values = _read_result_file(github_output)
    run_json = json.loads(Path(values["run_json"]).read_text(encoding="utf-8"))
    assert values["verdict"] == run_json["verdict"] == "PASS"
    assert values["run_id"] == run_json["id"]


def test_github_output_flag_overrides_env_and_appends_preserving_existing_lines(
    workspace, tmp_path
):
    env_output = tmp_path / "env-output.txt"
    flag_output = tmp_path / "flag-output.txt"
    # Existing content without a trailing newline (multi-byte UTF-8) must remain intact.
    flag_output.write_text("prior=café", encoding="utf-8")
    result = _run(
        *_drive_args(workspace),
        "--github-output",
        str(flag_output),
        env={"GITHUB_OUTPUT": str(env_output)},
    )
    assert result.exit_code == 0, result.stderr
    assert not env_output.exists()
    lines = flag_output.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "prior=café"
    values = dict(line.split("=", 1) for line in lines[1:])
    run_json = json.loads(Path(values["run_json"]).read_text(encoding="utf-8"))
    assert values["verdict"] == "PASS"
    assert values["run_id"] == run_json["id"]


@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_or_whitespace_github_output_is_unset(workspace, tmp_path, monkeypatch, raw):
    cwd = tmp_path / "isolated-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    result = _run(*_drive_args(workspace), "--github-output", raw, env={"GITHUB_OUTPUT": raw})
    assert result.exit_code == 0, result.stderr
    assert list(cwd.iterdir()) == []


def test_github_output_directory_exits_1_before_writing_run(workspace, tmp_path):
    directory = tmp_path / "dir-output"
    directory.mkdir()
    result = _run(*_drive_args(workspace), "--github-output", str(directory))
    _assert_execution_failure(result, "is a directory", str(directory))
    assert not workspace["out"].exists()


def test_github_output_is_not_written_when_run_fails_before_recording(
    workspace, tmp_path, monkeypatch
):
    github_output = tmp_path / "github-output.txt"
    github_output.write_text("keep=1\n", encoding="utf-8")

    # Config / evaluator refusal writes no run folder and leaves GITHUB_OUTPUT untouched.
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--github-output",
        str(github_output),
    )
    assert result.exit_code == 1
    assert github_output.read_text(encoding="utf-8") == "keep=1\n"

    # setup() failure writes no run folder and leaves GITHUB_OUTPUT untouched.
    _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "raise-setup")
    sim_result = _run(
        *_drive_args(workspace), "--sim", "spy", "--github-output", str(github_output)
    )
    assert sim_result.exit_code == 1
    assert github_output.read_text(encoding="utf-8") == "keep=1\n"


@pytest.mark.parametrize("via_env", [False, True])
def test_github_output_is_written_when_open_loop_error_trial_is_recorded(
    workspace, tmp_path, monkeypatch, via_env
):
    _register_spy_sim(tmp_path / "spysim", monkeypatch)
    monkeypatch.setenv("SPY_SIM_MODE", "raise-run")
    github_output = tmp_path / "github-output.txt"
    github_output.write_text("existing=yes\n", encoding="utf-8")
    result_file = tmp_path / "result.env"
    args = [*_drive_args(workspace), "--sim", "spy", "--result-file", str(result_file)]
    env = None
    if via_env:
        env = {"GITHUB_OUTPUT": str(github_output)}
    else:
        args += ["--github-output", str(github_output)]
    result = _run(*args, env=env)
    _assert_execution_failure(result, "'spy'", "run() failed", "run exploded")
    run_json = _assert_open_loop_error_recorded(workspace["out"], set(), "run() failed")
    assert not result_file.exists()

    lines = github_output.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "existing=yes"
    values = dict(line.split("=", 1) for line in lines[1:])
    doc = json.loads(run_json.read_text(encoding="utf-8"))
    assert values == {
        "run_json": str(run_json),
        "run_id": doc["id"],
        "verdict": "INCONCLUSIVE",
    }
