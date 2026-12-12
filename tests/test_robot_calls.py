# SPDX-License-Identifier: Apache-2.0
"""Robot calls catch SystemExit and stop at a bounded timeout (#28).

``apply()`` is not called. A call that raises ``SystemExit`` exits 1 with a
message, the same way any other robot failure does. A call that outlives
``--robot-timeout`` does too.
"""

from __future__ import annotations

import inspect
import json
import sys
import textwrap
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import run_command, verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    DEFAULT_ROBOT_CALL_TIMEOUT_S,
    MAX_ROBOT_CALL_TIMEOUT_S,
    VerificationExecutionError,
    run_verification,
)

HANG_S = "2"
TIMEOUT_S = "0.5"
TRIAL = "call-trial"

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

OPEN_ROBOT = textwrap.dedent(
    """\
    import os
    import time

    from livingproof_robot import RobotCapability, RobotObservation

    CALLS = []
    BUILT = 0


    class OpenRobot:
        def capabilities(self):
            CALLS.append("capabilities")
            mode = os.environ.get("CALL_MODE", "")
            if mode == "exit-capabilities":
                raise SystemExit(3)
            if mode == "hang-capabilities":
                time.sleep(float(os.environ["CALL_HANG_S"]))
            if mode == "interrupt-capabilities":
                raise KeyboardInterrupt
            return [RobotCapability(name="open", version="1")]

        def apply(self, inputs):
            CALLS.append("apply")
            raise AssertionError("apply() must not be called")

        def observe(self):
            CALLS.append("observe")
            mode = os.environ.get("CALL_MODE", "")
            if mode == "exit-observe":
                raise SystemExit(3)
            if mode == "hang-observe":
                time.sleep(float(os.environ["CALL_HANG_S"]))
            return RobotObservation(time_s=0.0, values={"standing": True})


    def build():
        global BUILT
        BUILT += 1
        return OpenRobot()
    """
)

CTL_ROBOT = textwrap.dedent(
    """\
    import os
    import time

    from livingproof_robot import RobotCapability, RobotModel, RobotObservation

    CALLS = []


    class CtlRobot:
        def capabilities(self):
            CALLS.append("capabilities")
            return [RobotCapability(name="ctl", version="1")]

        def apply(self, inputs):
            CALLS.append("apply")
            raise AssertionError("apply() must not be called")

        def observe(self):
            CALLS.append("observe")
            return RobotObservation(time_s=0.0, values={"standing": True})

        def model(self):
            CALLS.append("model")
            mode = os.environ.get("CALL_MODE", "")
            if mode == "exit-model":
                raise SystemExit(3)
            if mode == "hang-model":
                time.sleep(float(os.environ["CALL_HANG_S"]))
            return RobotModel(
                format="mjcf", path="models/ctl.xml", sha256="a" * 64, base_body="pelvis",
                keyframe=None, actuators=("hip",), sensors=("imu",), control_dt_s=0.02,
            )

        def control(self, sensors, command):
            CALLS.append("control")
            mode = os.environ.get("CALL_MODE", "")
            if mode == "exit-control":
                raise SystemExit(3)
            if mode == "hang-control":
                time.sleep(float(os.environ["CALL_HANG_S"]))
            return {"hip": 0.1}


    def build():
        return CtlRobot()
    """
)

LOOP_SIM = textwrap.dedent(
    """\
    from livingproof_sim import SimulationObservation

    EVENTS = []


    class LoopSimulator:
        def setup(self, config):
            EVENTS.append("setup")

        def run(self, trial):
            EVENTS.append("run")
            return [SimulationObservation(step=0, time_s=0.0, values={})]

        def run_with_robot(self, trial, robot):
            EVENTS.append("run_with_robot")
            robot.control({}, trial["command"])
            return [SimulationObservation(step=0, time_s=0.0, values={})]

        def stop(self):
            EVENTS.append("stop")


    def build():
        return LoopSimulator()
    """
)


def _runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _plugin(directory: Path, monkeypatch, group: str, name: str, module: str, source: str):
    directory.mkdir(parents=True, exist_ok=True)
    dist = directory / f"{module}-0.0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {module.replace('_', '-')}\nVersion: 0.0.1\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        f"[livingproof.{group}]\n{name} = {module}:build\n",
        encoding="utf-8",
    )
    (directory / f"{module}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(module, None)
    return __import__(module)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "call_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    monkeypatch.delenv("CALL_MODE", raising=False)
    monkeypatch.delenv("CALL_HANG_S", raising=False)
    monkeypatch.delenv("LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT", raising=False)
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "call",
                "grading": "none",
                "entrypoint": {"module": "call_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    return {"dir": tmp_path, "out": tmp_path / "out"}


def _config(workspace, **trial) -> Path:
    path = workspace["dir"] / "config.json"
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


def _run(*args: str, env: dict[str, str] | None = None):
    return _runner().invoke(verify, ["run", *args], env=env)


def _assert_exit_1(result, message: str, out: Path) -> None:
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.exception.code == 1
    assert result.stderr == f"Error: {message}\n"
    assert "Traceback" not in (result.output or "")
    assert "Traceback" not in (result.stderr or "")
    assert not out.exists()


def _assert_exit_1_recorded(result, message: str, out: Path) -> None:
    """A closed-loop robot call failed: exit 1, and the trial is recorded as ERROR."""
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.exception.code == 1
    assert "Traceback" not in (result.output or "")
    assert "Traceback" not in (result.stderr or "")
    (run_json,) = out.glob("runs/*/run.json")
    assert result.stderr == f"Error: {message}. The trial is recorded as ERROR in {run_json}.\n"
    run = json.loads(run_json.read_text(encoding="utf-8"))
    assert run["verdict"] == "INCONCLUSIVE"
    (manifest,) = [a for a in run["artifacts"] if a["role"] == "evidence-manifest"]
    recorded = json.loads((run_json.parent / manifest["path"]).read_text(encoding="utf-8"))
    assert recorded["trial"]["outcome"] == "ERROR"
    (stop,) = [a for a in run["artifacts"] if a["role"] == "stop-record"]
    record = json.loads((run_json.parent / stop["path"]).read_text(encoding="utf-8"))
    assert record["outcome"] == "execution-error"
    assert record["error"] == message


def _open(workspace, monkeypatch):
    return _plugin(
        workspace["dir"] / "open", monkeypatch, "robots", "callbot", "call_robot", OPEN_ROBOT
    )


def _closed(workspace, monkeypatch):
    robot = _plugin(
        workspace["dir"] / "ctl", monkeypatch, "robots", "callbot", "call_ctl", CTL_ROBOT
    )
    sim = _plugin(workspace["dir"] / "sim", monkeypatch, "sims", "callsim", "call_sim", LOOP_SIM)
    return robot, sim


# --- SystemExit -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("exit-capabilities", "Robot 'callbot' capabilities() failed: SystemExit(3)"),
        ("exit-observe", "Robot 'callbot' observe() failed: SystemExit(3)"),
    ],
)
def test_system_exit_from_an_open_loop_robot_call_exits_1(workspace, monkeypatch, mode, message):
    robot = _open(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", mode)
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
    )
    _assert_exit_1(result, message, workspace["out"])
    assert result.exception.code != 3
    assert "apply" not in robot.CALLS
    assert robot.BUILT == 1


@pytest.mark.parametrize(
    ("mode", "message", "events"),
    [
        ("exit-model", "Robot 'callbot' model() failed: SystemExit(3)", []),
        (
            "exit-control",
            "Robot 'callbot' control() failed on tick 1: SystemExit(3)",
            ["setup", "run_with_robot", "stop"],
        ),
    ],
)
def test_system_exit_from_a_closed_loop_robot_call_exits_1(
    workspace, monkeypatch, mode, message, events
):
    robot, sim = _closed(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", mode)
    result = _run(
        "--config",
        str(_config(workspace, duration_s=0.1)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
        "--sim",
        "callsim",
    )
    if mode == "exit-control":
        _assert_exit_1_recorded(result, message, workspace["out"])
    else:
        _assert_exit_1(result, message, workspace["out"])
    assert "apply" not in robot.CALLS
    assert sim.EVENTS == events


# --- timeout ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "message", "calls"),
    [
        (
            "hang-capabilities",
            "Robot 'callbot' capabilities() failed: timed out after 0.5 seconds",
            ["capabilities"],
        ),
        (
            "hang-observe",
            "Robot 'callbot' observe() failed: timed out after 0.5 seconds",
            ["capabilities", "observe"],
        ),
    ],
)
def test_open_loop_robot_call_timeout_exits_1(workspace, monkeypatch, mode, message, calls):
    robot = _open(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", mode)
    monkeypatch.setenv("CALL_HANG_S", HANG_S)
    started = time.monotonic()
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
        "--robot-timeout",
        TIMEOUT_S,
    )
    elapsed = time.monotonic() - started
    _assert_exit_1(result, message, workspace["out"])
    assert elapsed < 1.5
    assert robot.CALLS == calls
    assert "apply" not in robot.CALLS


@pytest.mark.parametrize("via_env", [False, True])
def test_robot_call_timeout_comes_from_the_flag_or_the_environment(workspace, monkeypatch, via_env):
    robot = _open(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", "hang-capabilities")
    monkeypatch.setenv("CALL_HANG_S", HANG_S)
    args = [
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
    ]
    env = None
    if via_env:
        env = {"LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT": TIMEOUT_S}
    else:
        args += ["--robot-timeout", TIMEOUT_S]
    started = time.monotonic()
    result = _run(*args, env=env)
    assert time.monotonic() - started < 1.5
    _assert_exit_1(
        result,
        "Robot 'callbot' capabilities() failed: timed out after 0.5 seconds",
        workspace["out"],
    )
    assert robot.CALLS == ["capabilities"]
    assert "apply" not in robot.CALLS


def test_robot_timeout_flag_beats_the_environment_variable(workspace, monkeypatch):
    robot = _open(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", "hang-capabilities")
    monkeypatch.setenv("CALL_HANG_S", HANG_S)
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
        "--robot-timeout",
        "30",
        env={"LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT": TIMEOUT_S},
    )
    assert result.exit_code == 0, result.stderr
    assert robot.CALLS == ["capabilities", "observe"]
    assert "apply" not in robot.CALLS


@pytest.mark.parametrize(
    ("mode", "message", "events"),
    [
        (
            "hang-model",
            "Robot 'callbot' model() failed: timed out after 0.5 seconds",
            [],
        ),
        (
            "hang-control",
            "Robot 'callbot' control() failed on tick 1: timed out after 0.5 seconds",
            ["setup", "run_with_robot", "stop"],
        ),
    ],
)
def test_closed_loop_robot_call_timeout_exits_1(workspace, monkeypatch, mode, message, events):
    robot, sim = _closed(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", mode)
    monkeypatch.setenv("CALL_HANG_S", HANG_S)
    started = time.monotonic()
    result = _run(
        "--config",
        str(_config(workspace, duration_s=0.1)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
        "--sim",
        "callsim",
        "--robot-timeout",
        TIMEOUT_S,
    )
    elapsed = time.monotonic() - started
    if mode == "hang-control":
        _assert_exit_1_recorded(result, message, workspace["out"])
    else:
        _assert_exit_1(result, message, workspace["out"])
    assert elapsed < 1.5
    assert "apply" not in robot.CALLS
    assert sim.EVENTS == events


# --- the bound and the default ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "-1", "601", "inf", "nan"])
def test_robot_timeout_outside_the_bound_exits_1(workspace, value):
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot-timeout",
        value,
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.exception.code == 1
    assert "Robot call timeout must be a number of seconds greater than 0 and at most 600" in (
        result.stderr
    )
    assert "Traceback" not in (result.stderr or "")
    assert not workspace["out"].exists()


def test_robot_timeout_allows_the_maximum(workspace):
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot-timeout",
        "600",
    )
    assert result.exit_code == 0, result.stderr
    assert list(workspace["out"].glob("runs/*/run.json"))


@pytest.mark.parametrize("value", [True, False, "60", None, 0, -0.1, 600.1])
def test_runner_rejects_a_robot_timeout_outside_the_bound(workspace, value):
    with pytest.raises(VerificationExecutionError, match="Robot call timeout") as caught:
        run_verification(_config(workspace), workspace["out"], robot_timeout_s=value)
    assert "600" in str(caught.value)
    assert not workspace["out"].exists()


def test_robot_timeout_that_is_not_a_number_is_a_usage_error(workspace):
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot-timeout",
        "later",
    )
    assert result.exit_code == 2
    assert "--robot-timeout" in result.stderr
    assert not workspace["out"].exists()


def test_robot_timeout_defaults_to_60_seconds_and_at_most_600():
    option = next(param for param in run_command.params if "--robot-timeout" in param.opts)
    assert list(option.opts) == ["--robot-timeout"]
    assert option.name == "robot_timeout_s"
    assert option.envvar == "LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT"
    assert option.default == DEFAULT_ROBOT_CALL_TIMEOUT_S == 60
    assert MAX_ROBOT_CALL_TIMEOUT_S == 600
    parameter = inspect.signature(run_verification).parameters["robot_timeout_s"]
    assert parameter.default == DEFAULT_ROBOT_CALL_TIMEOUT_S


def test_readme_help_and_index_document_the_robot_call_timeout():
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    index = (root / "docs" / "index.md").read_text(encoding="utf-8")
    help_text = _runner().invoke(verify, ["run", "--help"]).output
    for text in (readme, index, help_text):
        assert "--robot-timeout" in text
        assert "SystemExit" in text
        assert "apply()" in text
    assert "default is 60" in readme
    assert "maximum is 600" in readme
    assert "LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT" in readme
    assert "LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT" in help_text
    assert "default is 60" in help_text
    assert "at most 600" in help_text
    assert "default is 60" in index
    assert "maximum is 600" in index


def test_keyboard_interrupt_from_a_robot_call_propagates(workspace, monkeypatch):
    robot = _open(workspace, monkeypatch)
    monkeypatch.setenv("CALL_MODE", "interrupt-capabilities")
    with pytest.raises(KeyboardInterrupt):
        run_verification(_config(workspace), workspace["out"], robot="callbot", robot_timeout_s=30)
    assert robot.CALLS == ["capabilities"]
    assert "apply" not in robot.CALLS
    assert not workspace["out"].exists()


def test_a_finished_robot_call_still_does_not_call_apply(workspace, monkeypatch):
    robot = _open(workspace, monkeypatch)
    result = _run(
        "--config",
        str(_config(workspace)),
        "--output",
        str(workspace["out"]),
        "--robot",
        "callbot",
        "--robot-timeout",
        "10",
    )
    assert result.exit_code == 0, result.stderr
    assert robot.CALLS == ["capabilities", "observe"]
    assert robot.BUILT == 1
