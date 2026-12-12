# SPDX-License-Identifier: Apache-2.0
"""The verifier closes the loop between a controllable robot and a controlled simulator (#42).

With ``trial.duration_s`` set, a simulator that has ``run_with_robot`` and a robot that has
``model`` and ``control``, the verifier hands the robot to the simulator, which calls
``control`` every control period. Everything else keeps today's open-loop path.
"""

from __future__ import annotations

import hashlib
import json
import sys
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run
from livingproof_robot import RobotModel, RobotSchemaError, load_robot
from livingproof_sim import ContractValidationError
from mcap.reader import make_reader

from livingproof_verifier import runner as verifier_runner
from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification

ROOT = Path(__file__).resolve().parents[1]
TRIAL = "closed-loop"
WORLD = {"id": "hallway-open", "version": "0.1.0"}
WALK = {"velocity_command": [0.5, 0.0, 0.0]}  # walk-hallway's command
SIM_PATH = f"trials/{TRIAL}/observation/sim-observations.mcap"
ROBOT_PATH = f"trials/{TRIAL}/observation/observations.mcap"

EVALUATOR = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
# Record the {evidence_manifest} path this process was given, and the JSON at that path.
Path(__file__).with_name("received_manifest.json").write_text(
    json.dumps(
        {
            "path": str(args.manifest),
            "manifest": json.loads(args.manifest.read_text(encoding="utf-8")),
        }
    ),
    encoding="utf-8",
)
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""

# A controllable robot. Its targets differ on every tick, so a test can tell the ticks apart.
CTL_ROBOT = textwrap.dedent(
    """\
    import os

    from livingproof_robot import RobotCapability, RobotModel, RobotObservation

    CALLS = []
    MODELS = []
    BUILT = []


    class CtlRobot:
        def capabilities(self):
            return [RobotCapability(name="ctl", version="1.0")]

        def apply(self, inputs):
            raise AssertionError("apply() must not be called")

        def observe(self):
            return RobotObservation(time_s=0.0, values={"standing": True})

        def model(self):
            MODELS.append(1)
            mode = os.environ.get("CTL_MODE", "")
            if mode == "raise-model":
                raise RuntimeError("model exploded")
            dt = {"bad-dt": 0.0, "slow-dt": 5.0, "tiny-dt": 1e-6}.get(mode, 0.02)
            return RobotModel(
                format="mjcf", path="models/ctl.xml", sha256="a" * 64, base_body="pelvis",
                keyframe=None, actuators=("hip", "knee"), sensors=("imu",), control_dt_s=dt,
            )

        def control(self, sensors, command):
            tick = len(CALLS) + 1
            CALLS.append({"tick": tick, "sensors": sensors, "command": command})
            if os.environ.get("CTL_MODE") == "raise-on-7" and tick == 7:
                raise RuntimeError("control exploded")
            return {"hip": tick / 10, "knee": -tick / 10}


    def build():
        BUILT.append(1)
        return CtlRobot()
    """
)

# An observe-only robot: no model() or control().
PLAIN_ROBOT = textwrap.dedent(
    """\
    from livingproof_robot import RobotCapability, RobotObservation


    class PlainRobot:
        def capabilities(self):
            return [RobotCapability(name="plain", version="1.0")]

        def apply(self, inputs):
            return None

        def observe(self):
            return RobotObservation(time_s=0.5, values={"standing": True})


    def build():
        return PlainRobot()
    """
)

# A controlled simulator that records how it was driven. It calls control every period.
LOOP_SIM = textwrap.dedent(
    """\
    import os

    from livingproof_sim import SimulationObservation

    EVENTS = []
    SETUP = []
    LOOPS = []
    RUNS = []
    CAUGHT = []


    class LoopSimulator:
        def setup(self, config):
            EVENTS.append("setup")
            SETUP.append(config)

        def run(self, trial):
            EVENTS.append("run")
            RUNS.append(trial)
            return [SimulationObservation(step=0, time_s=0.0, values={"open": True})]

        def run_with_robot(self, trial, robot):
            EVENTS.append("run_with_robot")
            LOOPS.append((trial, robot))
            robot.model()  # a simulator may ask for the model again; the robot is asked once
            mode = os.environ.get("LOOP_SIM_MODE", "")
            if trial["steps"] > 100_000:  # a runaway loop fails the test instead of hanging it
                raise RuntimeError(f"the test double will not run {trial['steps']} steps")
            observations = [SimulationObservation(step=0, time_s=0.0, values={"targets": {}})]
            if mode == "no-control":
                return observations
            steps = trial["steps"]
            if mode == "short":
                steps = steps // 2
            elif mode == "extra":
                steps += 1
            targets = {}
            caught = None
            for tick in range(1, steps + 1):
                try:
                    targets = robot.control(dict(observations[-1].values), dict(trial["command"]))
                except Exception as exc:
                    if mode == "wrap":
                        raise RuntimeError(f"simulator lost the robot: {exc}") from exc
                    if mode == "swallow-stop":
                        request = getattr(exc, "request", None)
                        CAUGHT.append(
                            (
                                type(exc).__name__,
                                getattr(request, "tick", None),
                                getattr(request, "reason", None),
                            )
                        )
                        continue
                    if mode == "continue-reraise":
                        if caught is None:
                            caught = exc
                        request = getattr(exc, "request", None)
                        CAUGHT.append(
                            (
                                type(exc).__name__,
                                getattr(request, "tick", None),
                                getattr(request, "reason", None),
                            )
                        )
                        continue
                    if mode != "swallow":  # "swallow" keeps the previous targets and carries on
                        raise
                observations.append(
                    SimulationObservation(
                        step=tick, time_s=tick * 0.02, values={"targets": dict(targets)}
                    )
                )
            if mode == "continue-reraise" and caught is not None:
                raise caught
            if mode == "not-observations":
                return ["not an observation"]
            return observations

        def stop(self):
            EVENTS.append("stop")
            if os.environ.get("LOOP_SIM_STOP") == "raise":
                raise RuntimeError("stop exploded")


    def build():
        return LoopSimulator()
    """
)

# A simulator with only setup, run and stop.
OPEN_SIM = textwrap.dedent(
    """\
    from livingproof_sim import SimulationObservation

    EVENTS = []
    SETUP = []


    class OpenSimulator:
        def setup(self, config):
            EVENTS.append("setup")
            SETUP.append(config)

        def run(self, trial):
            EVENTS.append("run")
            return [SimulationObservation(step=0, time_s=0.0, values={"open": True})]

        def stop(self):
            EVENTS.append("stop")


    def build():
        return OpenSimulator()
    """
)


def _plugin(directory: Path, monkeypatch, group: str, name: str, module: str, source: str):
    """Install a plugin through real entry-point metadata on ``sys.path`` and import it."""
    directory.mkdir(parents=True, exist_ok=True)
    dist = directory / f"{module}-0.0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {module.replace('_', '-')}\nVersion: 0.0.1\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        f"[livingproof.{group}]\n{name} = {module}:build\n", encoding="utf-8"
    )
    (directory / f"{module}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(directory))
    sys.modules.pop(module, None)
    return __import__(module)


@pytest.fixture
def plugins(tmp_path, monkeypatch):
    """The controllable robot, the observe-only robot and the two spy simulators."""
    monkeypatch.delenv("CTL_MODE", raising=False)
    monkeypatch.delenv("LOOP_SIM_MODE", raising=False)
    monkeypatch.delenv("LOOP_SIM_STOP", raising=False)
    return {
        "ctl": _plugin(tmp_path / "p1", monkeypatch, "robots", "ctl", "ctl_robot", CTL_ROBOT),
        "plain": _plugin(
            tmp_path / "p2", monkeypatch, "robots", "plain", "plain_robot", PLAIN_ROBOT
        ),
        "loop": _plugin(tmp_path / "p3", monkeypatch, "sims", "loop", "loop_sim", LOOP_SIM),
        "open": _plugin(tmp_path / "p4", monkeypatch, "sims", "open", "open_sim", OPEN_SIM),
    }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "loop_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "loop",
                "grading": "robot",
                "entrypoint": {"module": "loop_eval"},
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
                "trial": {
                    "name": TRIAL,
                    "world": WORLD,
                    "evidence_manifest": "manifest.json",
                    **trial,
                },
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(workspace, robot, sim, **trial):
    return run_verification(_config(workspace, **trial), workspace["out"], robot=robot, sim=sim)


def _messages(path: Path) -> list[dict]:
    with path.open("rb") as handle:
        return [json.loads(message.data) for _s, _c, message in make_reader(handle).iter_messages()]


def _loop_ticks(run_json: Path) -> list[dict]:
    """The robot MCAP messages that record a control call (the observe() message has no tick)."""
    return [m for m in _messages(run_json.parent / ROBOT_PATH) if "tick" in m["values"]]


def _failure(workspace, robot, sim, *needles, **trial):
    with pytest.raises(VerificationExecutionError) as caught:
        _run(workspace, robot, sim, **trial)
    for needle in needles:
        assert needle in str(caught.value), str(caught.value)
    assert not workspace["out"].exists()


def _manifest_trial(run_folder: Path, result: dict) -> tuple[dict, dict]:
    """The recorded manifest's ``trial`` and the trial file it points at, digest checked."""
    (artifact,) = [item for item in result["artifacts"] if item["role"] == "evidence-manifest"]
    manifest_path = run_folder / artifact["path"]
    trial = json.loads(manifest_path.read_text(encoding="utf-8"))["trial"]
    assert trial["name"] == result["trial"]["name"] == TRIAL
    assert trial["path"] == f"trials/{TRIAL}/trial.json"
    trial_file = manifest_path.parent / trial["path"]
    assert trial["sha256"] == hashlib.sha256(trial_file.read_bytes()).hexdigest()
    return trial, json.loads(trial_file.read_text(encoding="utf-8"))


def _assert_error_recorded(out: Path, *needles: str) -> Path:
    """The closed loop failed, and its run folder still records the trial as ERROR.

    run.json has verdict INCONCLUSIVE (never FAIL) and no evaluator; the recorded
    manifest has ``trial.outcome`` ERROR; ``stop.json`` is livingproof-sim's
    ``execution-error`` record with the error text. Returns the run.json path.
    """
    (run_json,) = out.glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(out)
    result = json.loads(run_json.read_text(encoding="utf-8"))
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["evaluators"] == []
    trial, trial_document = _manifest_trial(run_json.parent, result)
    assert trial["outcome"] == "ERROR"
    assert not (isinstance(trial_document, dict) and "end" in trial_document)
    (stop,) = [item for item in result["artifacts"] if item["role"] == "stop-record"]
    record = json.loads((run_json.parent / stop["path"]).read_text(encoding="utf-8"))
    assert record["outcome"] == "execution-error"
    for needle in needles:
        assert needle in record["error"], record["error"]
    return run_json


def _recorded_error(workspace, robot, sim, *needles, **trial) -> str:
    """Run a closed loop that fails: it still raises, and it records the trial as ERROR."""
    with pytest.raises(VerificationExecutionError) as caught:
        _run(workspace, robot, sim, **trial)
    message = str(caught.value)
    for needle in needles:
        assert needle in message, message
    run_json = _assert_error_recorded(workspace["out"], *needles)
    assert message.endswith(f"The trial is recorded as ERROR in {run_json}.")
    return message


# --- the closed loop, with the mock robot and the mock simulator -----------------------------


def test_mock_robot_and_mock_sim_close_the_loop(workspace):
    outcome = _run(workspace, "mock", "mock", duration_s=1.0)
    run_json = outcome.result_path
    # 1.0 s at the mock robot's 0.02 s control period: 50 control calls, and the simulator
    # observes the start plus the state after each one.
    ticks = _loop_ticks(run_json)
    assert [m["values"]["tick"] for m in ticks] == list(range(1, 51))
    mock_actuators = load_robot("mock").model().to_config()["actuators"]
    assert all(set(m["values"]["actuator_targets"]) == set(mock_actuators) for m in ticks)
    sim = _messages(run_json.parent / SIM_PATH)
    assert [m["step"] for m in sim] == list(range(51))
    assert [m["time_s"] for m in sim] == pytest.approx([i * 0.02 for i in range(51)])
    # The simulator's own record shows the loop ran: it carries the robot model it was set up with.
    assert sim[1]["values"]["robot_model"] == load_robot("mock").model().to_config()
    verify_run(run_json.parent)
    assert_conforms(workspace["out"])
    assert outcome.result["provenance"]["simulator"]["name"] == "mock"


def test_the_robots_own_observation_is_still_recorded_first(workspace):
    run_json = _run(workspace, "mock", "mock", duration_s=0.1).result_path
    messages = _messages(run_json.parent / ROBOT_PATH)
    observed = load_robot("mock").observe()
    assert messages[0] == {"time_s": observed.time_s, "values": observed.values}
    assert [m["values"]["tick"] for m in messages[1:]] == [1, 2, 3, 4, 5]


def test_control_is_called_every_tick_with_the_mock_simulators_own_record(workspace, monkeypatch):
    from livingproof_sim import FakeSimulator

    sims: list[FakeSimulator] = []
    original = FakeSimulator.__init__

    def spy(self, *args, **kwargs):
        original(self, *args, **kwargs)
        sims.append(self)

    monkeypatch.setattr(FakeSimulator, "__init__", spy)
    _run(workspace, "mock", "mock", duration_s=0.2, command=WALK)
    (sim,) = sims
    assert [call["tick"] for call in sim.control_calls] == list(range(1, 11))
    assert sim.run_trials == [{"name": TRIAL, "steps": 10, "command": WALK}]
    assert all(call["command"] == WALK for call in sim.control_calls)


# --- the verifier hands the robot over, and records what it returns ---------------------------


def test_the_simulator_gets_the_robot_and_run_is_not_used(workspace, plugins):
    _run(workspace, "ctl", "loop", duration_s=1.0)
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    assert plugins["loop"].RUNS == []
    ((trial, robot),) = plugins["loop"].LOOPS
    assert trial == {"name": TRIAL, "steps": 50, "command": {}}
    assert callable(robot.control) and callable(robot.model)
    assert len(plugins["ctl"].CALLS) == 50


def test_each_ticks_targets_are_recorded_in_order_and_reach_the_simulator(workspace, plugins):
    run_json = _run(workspace, "ctl", "loop", duration_s=1.0).result_path
    expected = [{"hip": t / 10, "knee": -t / 10} for t in range(1, 51)]
    ticks = _loop_ticks(run_json)
    assert [m["values"]["tick"] for m in ticks] == list(range(1, 51))
    assert [m["values"]["actuator_targets"] for m in ticks] == expected
    assert [m["time_s"] for m in ticks] == pytest.approx([t * 0.02 for t in range(50)])
    sim = _messages(run_json.parent / SIM_PATH)
    assert len(sim) == 51
    assert [m["values"]["targets"] for m in sim[1:]] == expected


def test_the_robot_model_reaches_sim_setup_with_the_existing_keys(workspace, plugins):
    _run(workspace, "ctl", "loop", duration_s=1.0)
    (config,) = plugins["loop"].SETUP
    assert set(config) == {"trial", "world", "robot", "robot_model", "media_dir"}
    assert (config["trial"], config["world"], config["robot"]) == (TRIAL, WORLD, "ctl")
    assert config["robot_model"] == plugins["ctl"].CtlRobot().model().to_config()
    assert set(config["robot_model"]) == {
        "format", "path", "sha256", "base_body", "keyframe", "actuators", "sensors", "control_dt_s"
    }  # fmt: skip


def test_model_is_asked_once(workspace, plugins):
    _run(workspace, "ctl", "loop", duration_s=1.0)
    assert len(plugins["ctl"].MODELS) == 1


def test_the_trial_command_reaches_every_control_call_unchanged(workspace, plugins):
    command = {"velocity_command": [0.5, -0.1, 0.2]}
    _run(workspace, "ctl", "loop", duration_s=0.5, command=command)
    calls = plugins["ctl"].CALLS
    assert len(calls) == 25
    assert all(call["command"] == command for call in calls)
    ((trial, _robot),) = plugins["loop"].LOOPS
    assert trial["command"] == command


def test_the_command_defaults_to_empty(workspace, plugins):
    _run(workspace, "ctl", "loop", duration_s=0.1)
    assert all(call["command"] == {} for call in plugins["ctl"].CALLS)


@pytest.mark.parametrize(
    ("duration", "steps"), [(0.02, 1), (0.5, 25), (0.51, 26), (1, 50), (600, 30000)]
)
def test_ticks_are_the_duration_over_the_control_period(workspace, plugins, duration, steps):
    _run(workspace, "ctl", "loop", duration_s=duration)
    ((trial, _robot),) = plugins["loop"].LOOPS
    assert trial["steps"] == steps


# --- failures ---------------------------------------------------------------------------------


@pytest.mark.parametrize("sim_mode", ["", "wrap"])
def test_control_raising_on_tick_7_names_the_robot_and_tick(
    workspace, plugins, monkeypatch, sim_mode
):
    monkeypatch.setenv("CTL_MODE", "raise-on-7")
    monkeypatch.setenv("LOOP_SIM_MODE", sim_mode)
    _recorded_error(
        workspace, "ctl", "loop", "Robot 'ctl'", "tick 7", "control exploded", duration_s=1.0
    )
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    assert len(plugins["ctl"].CALLS) == 7


def test_a_simulator_that_swallows_the_tick_7_failure_still_fails_the_run(
    workspace, plugins, monkeypatch
):
    monkeypatch.setenv("CTL_MODE", "raise-on-7")
    monkeypatch.setenv("LOOP_SIM_MODE", "swallow")
    _recorded_error(
        workspace, "ctl", "loop", "Robot 'ctl'", "tick 7", "control exploded", duration_s=1.0
    )
    # The simulator carried on to the end of the loop, and the run failed anyway.
    assert len(plugins["ctl"].CALLS) == 50
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    assert plugins["loop"].EVENTS.count("stop") == 1


def test_a_swallowing_simulator_fails_the_run_from_the_cli_and_records_error(
    workspace, plugins, monkeypatch
):
    monkeypatch.setenv("CTL_MODE", "raise-on-7")
    monkeypatch.setenv("LOOP_SIM_MODE", "swallow")
    result = _cli(_config(workspace, duration_s=1.0), workspace, "--robot", "ctl", "--sim", "loop")
    assert result.exit_code == 1
    assert "Robot 'ctl' control() failed on tick 7: control exploded" in result.stderr
    assert plugins["loop"].EVENTS.count("stop") == 1
    _assert_error_recorded(workspace["out"], "control exploded")


def test_each_recorded_tick_is_the_calls_own_tick(workspace, plugins, monkeypatch):
    # A tick whose call failed leaves a gap in the list of successful results. The recorded
    # ticks must still be the call numbers, not positions in that list. Run the recorder
    # directly, so the gap survives (a run with a failed call is refused as a whole).
    from livingproof_verifier.runner import (
        DEFAULT_ROBOT_CALL_TIMEOUT_S,
        _ClosedLoop,
        _ControlRecorder,
    )

    calls = []

    class Robot:
        def model(self):
            return RobotModel("mock", "", "0" * 64, "base", None, ("hip",), (), 0.02)

        def control(self, sensors, command):
            calls.append(1)
            if len(calls) == 7:
                raise RuntimeError("control exploded")
            return {"hip": len(calls) / 10}

    recorder = _ControlRecorder(Robot(), "ctl", DEFAULT_ROBOT_CALL_TIMEOUT_S)  # type: ignore[arg-type]
    for _ in range(10):
        try:
            recorder.control({}, {})
        except RuntimeError:
            pass
    loop = _ClosedLoop(recorder, "ctl", 10, 0.02, {}, {})
    recorded = [
        (o.values["tick"], o.values["actuator_targets"]["hip"]) for o in loop.robot_observations()
    ]
    assert recorded == [
        (1, 0.1),
        (2, 0.2),
        (3, 0.3),
        (4, 0.4),
        (5, 0.5),
        (6, 0.6),
        (8, 0.8),
        (9, 0.9),
        (10, 1.0),
    ]
    assert [o.time_s for o in loop.robot_observations()][6] == round(7 * 0.02, 9)


@pytest.mark.parametrize("mode", ["short", "extra"])
def test_a_simulator_that_calls_control_a_different_number_of_times_fails_the_run(
    workspace, plugins, monkeypatch, mode
):
    monkeypatch.setenv("LOOP_SIM_MODE", mode)
    calls = {"short": 25, "extra": 51}[mode]
    _recorded_error(
        workspace,
        "ctl",
        "loop",
        "robot 'ctl'",
        f"{calls} times",
        "planned 50 control ticks",
        duration_s=1.0,
    )
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    assert len(plugins["ctl"].CALLS) == calls


def test_control_failure_exits_1_from_the_cli_and_records_error(workspace, plugins, monkeypatch):
    monkeypatch.setenv("CTL_MODE", "raise-on-7")
    config = _config(workspace, duration_s=1.0)
    result = _cli(config, workspace, "--robot", "ctl", "--sim", "loop")
    assert result.exit_code == 1
    assert "Robot 'ctl' control() failed on tick 7: control exploded" in result.stderr
    assert "Traceback" not in result.stderr
    assert plugins["loop"].EVENTS.count("stop") == 1
    run_json = _assert_error_recorded(workspace["out"], "tick 7", "control exploded")
    assert f"The trial is recorded as ERROR in {run_json}." in result.stderr


def test_a_completed_loop_whose_stop_fails_records_error(workspace, plugins, monkeypatch):
    monkeypatch.setenv("LOOP_SIM_STOP", "raise")
    message = _recorded_error(
        workspace, "ctl", "loop", "Simulator 'loop' stop() failed: stop exploded", duration_s=1.0
    )
    assert "then also failed" not in message
    assert len(plugins["ctl"].CALLS) == 50
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]


def test_a_failed_loop_whose_stop_also_fails_records_both_errors(workspace, plugins, monkeypatch):
    monkeypatch.setenv("CTL_MODE", "raise-on-7")
    monkeypatch.setenv("LOOP_SIM_STOP", "raise")
    _recorded_error(
        workspace,
        "ctl",
        "loop",
        "Robot 'ctl' control() failed on tick 7: control exploded; "
        "simulator 'loop' stop() then also failed: stop exploded",
        duration_s=1.0,
    )
    assert plugins["loop"].EVENTS.count("stop") == 1


def test_a_completed_loop_that_returns_no_observations_records_error(
    workspace, plugins, monkeypatch
):
    monkeypatch.setenv("LOOP_SIM_MODE", "not-observations")
    _recorded_error(
        workspace, "ctl", "loop", "did not return a list of SimulationObservation", duration_s=1.0
    )
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]


def test_an_open_loop_stop_failure_records_error(workspace, plugins, monkeypatch):
    # No trial.duration_s: the open-loop run() path. Its trial is recorded as ERROR too.
    monkeypatch.setenv("LOOP_SIM_STOP", "raise")
    with pytest.raises(VerificationExecutionError) as caught:
        _run(workspace, "ctl", "loop")
    assert "Simulator 'loop' stop() failed: stop exploded" in str(caught.value)
    (run_json,) = workspace["out"].glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(workspace["out"])
    result = json.loads(run_json.read_text(encoding="utf-8"))
    assert result["verdict"] == "INCONCLUSIVE"
    trial, trial_document = _manifest_trial(run_json.parent, result)
    assert trial["outcome"] == "ERROR"
    assert isinstance(trial_document, list) and trial_document  # run() returned before stop()
    assert plugins["loop"].EVENTS == ["setup", "run", "stop"]


def _cli(config: Path, workspace, *args: str):
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:  # click 8.2 dropped mix_stderr and always separates stderr
        runner = CliRunner()
    return runner.invoke(
        verify, ["run", "--config", str(config), "--output", str(workspace["out"]), *args]
    )


def test_a_simulator_that_never_calls_control_did_not_close_the_loop(
    workspace, plugins, monkeypatch
):
    monkeypatch.setenv("LOOP_SIM_MODE", "no-control")
    _recorded_error(workspace, "ctl", "loop", "never called control()", "'ctl'", duration_s=1.0)
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]


@pytest.mark.parametrize("mode", ["raise-model", "bad-dt"])
def test_a_robot_whose_model_fails_never_reaches_sim_setup(workspace, plugins, monkeypatch, mode):
    monkeypatch.setenv("CTL_MODE", mode)
    _failure(workspace, "ctl", "loop", "Robot 'ctl'", "model()", duration_s=1.0)
    assert plugins["loop"].EVENTS == []


def test_a_duration_shorter_than_one_control_period_is_refused(workspace, plugins):
    _failure(workspace, "ctl", "loop", "0 control ticks", duration_s=0.001)
    assert plugins["loop"].EVENTS == []


def test_a_long_control_period_gives_few_ticks(workspace, plugins, monkeypatch):
    monkeypatch.setenv("CTL_MODE", "slow-dt")  # a 5 s period: 600 s is 120 ticks
    _run(workspace, "ctl", "loop", duration_s=600)
    ((trial, _robot),) = plugins["loop"].LOOPS
    assert trial["steps"] == 120


def test_more_ticks_than_the_cap_are_refused(workspace, plugins, monkeypatch):
    monkeypatch.setenv("CTL_MODE", "tiny-dt")  # 1e-6 s period: 600 s is 600 million ticks
    _failure(workspace, "ctl", "loop", "control ticks", "1000000", duration_s=600)
    assert plugins["loop"].EVENTS == []


@pytest.mark.parametrize(
    "trial",
    [
        {"duration_s": 0},
        {"duration_s": -1},
        {"duration_s": 600.5},
        {"duration_s": "1"},
        {"duration_s": True},
        {"duration_s": [1]},
        {"duration_s": 1.0, "command": []},
        {"duration_s": 1.0, "command": "walk"},
        {"duration_s": 1.0, "command": 3},
        {"command": ["no"]},
    ],
)
def test_invalid_duration_or_command_exit_1_before_anything_is_resolved(workspace, trial):
    # An unknown robot and simulator would fail to resolve; the config error must come first.
    config = _config(workspace, **trial)
    result = _cli(config, workspace, "--robot", "nope", "--sim", "nope")
    assert result.exit_code == 1
    assert "trial.duration_s" in result.stderr or "trial.command" in result.stderr
    assert "nope" not in result.stderr
    assert not workspace["out"].exists()


def test_non_json_numbers_in_the_command_are_refused(workspace):
    config = workspace["dir"] / "config.json"
    _config(workspace, duration_s=1.0)
    text = config.read_text(encoding="utf-8").replace(
        '"duration_s": 1.0', '"duration_s": 1.0, "command": {"x": NaN}'
    )
    config.write_text(text, encoding="utf-8")
    result = _cli(config, workspace, "--robot", "nope", "--sim", "nope")
    assert result.exit_code == 1
    assert "trial.command" in result.stderr
    assert not workspace["out"].exists()


# --- everything else keeps today's open-loop path ----------------------------------------------


def _open_loop_outputs(run_json: Path) -> tuple[list[dict], list[dict]]:
    return (
        _messages(run_json.parent / SIM_PATH),
        _messages(run_json.parent / ROBOT_PATH),
    )


def test_without_duration_the_mock_run_is_exactly_the_open_loop_run(workspace):
    run_json = _run(workspace, "mock", "mock").result_path
    sim, robot = _open_loop_outputs(run_json)
    # The existing mock system-test output: two simulator observations, the first carrying
    # the world; one robot observation. No control ticks.
    assert [m["step"] for m in sim] == [0, 1]
    assert sim[0]["values"]["world"] == WORLD
    assert len(robot) == 1 and "tick" not in robot[0]["values"]
    observed = load_robot("mock").observe()
    assert robot[0] == {"time_s": observed.time_s, "values": observed.values}


def test_a_command_without_duration_does_not_close_the_loop(workspace):
    plain = _run(workspace, "mock", "mock").result_path
    commanded = _run(workspace, "mock", "mock", command=WALK).result_path
    assert _open_loop_outputs(commanded) == _open_loop_outputs(plain)


def test_a_simulator_without_run_with_robot_keeps_run(workspace, plugins):
    run_json = _run(workspace, "ctl", "open", duration_s=1.0, command=WALK).result_path
    assert plugins["open"].EVENTS == ["setup", "run", "stop"]
    assert set(plugins["open"].SETUP[0]) == {"trial", "world", "robot", "media_dir"}
    assert plugins["ctl"].CALLS == [] and plugins["ctl"].MODELS == []
    sim, robot = _open_loop_outputs(run_json)
    assert len(sim) == 1 and len(robot) == 1


def test_a_robot_without_control_keeps_run(workspace, plugins):
    run_json = _run(workspace, "plain", "loop", duration_s=1.0).result_path
    assert plugins["loop"].EVENTS == ["setup", "run", "stop"]
    assert set(plugins["loop"].SETUP[0]) == {"trial", "world", "robot", "media_dir"}
    assert plugins["loop"].LOOPS == []
    _sim, robot = _open_loop_outputs(run_json)
    assert robot == [{"time_s": 0.5, "values": {"standing": True}}]


@pytest.mark.parametrize(("robot", "sim"), [("ctl", None), (None, "loop"), (None, None)])
def test_duration_needs_both_a_robot_and_a_simulator(workspace, plugins, robot, sim):
    _run(workspace, robot, sim, duration_s=1.0)
    assert plugins["ctl"].CALLS == [] and plugins["ctl"].MODELS == []
    assert plugins["loop"].LOOPS == []


# --- the manifest the evaluator is given ------------------------------------------------------


def _evidence_manifest_seen_by_evaluator(workspace) -> tuple[Path, dict]:
    """The ``{evidence_manifest}`` path ``loop_eval`` received, and the JSON it read there."""
    recorded = json.loads(
        (workspace["dir"] / "mods" / "received_manifest.json").read_text(encoding="utf-8")
    )
    return Path(recorded["path"]), recorded["manifest"]


def test_a_closed_loop_gives_the_evaluator_the_recorded_manifest(workspace):
    outcome = _run(workspace, "mock", "mock", duration_s=0.2)
    received, document = _evidence_manifest_seen_by_evaluator(workspace)
    run_folder = outcome.result_path.parent
    (artifact,) = [
        item for item in outcome.result["artifacts"] if item["role"] == "evidence-manifest"
    ]
    relative = artifact["path"]
    recorded = run_folder / relative
    configured = (workspace["dir"] / "manifest.json").resolve()
    # Evaluators run while the run folder is still being written. The published run is a
    # copy of that folder, so the absolute path does not survive: the path is that
    # folder's evidence-manifest artifact, and it is not the configured file.
    depth = len(Path(relative).parts)
    if len(received.parents) < depth:
        seen_relative = received.as_posix()
    else:
        seen_relative = received.relative_to(received.parents[depth - 1]).as_posix()
    assert seen_relative == relative
    assert received != configured
    assert json.loads(recorded.read_text(encoding="utf-8")) == document
    trial = document["trial"]
    assert trial["name"] == outcome.result["trial"]["name"] == TRIAL
    assert trial["path"] == f"trials/{TRIAL}/trial.json"
    assert trial["outcome"] == "PASS"
    trial_file = recorded.parent / trial["path"]
    assert trial["sha256"] == hashlib.sha256(trial_file.read_bytes()).hexdigest()
    assert "trial-01" not in json.dumps(document)
    assert "count" not in json.dumps(document)


def test_no_simulator_gives_the_evaluator_the_configured_manifest(workspace):
    _run(workspace, "mock", "")
    received, document = _evidence_manifest_seen_by_evaluator(workspace)
    configured = (workspace["dir"] / "manifest.json").resolve()
    assert received == configured
    assert document == json.loads(configured.read_text(encoding="utf-8"))


# --- dependency floors ------------------------------------------------------------------------


def test_the_stop_contract_requires_livingproof_sim_at_least_2_0_0():
    """The media_dir setup key first ships in livingproof-sim 2.0.0. The dependency stays a floor."""
    import re
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (spec,) = [d for d in project["project"]["dependencies"] if d.startswith("livingproof-sim")]
    assert "==" not in spec
    floor = tuple(
        int(x) for x in re.fullmatch(r"livingproof-sim>=(\d+)\.(\d+)\.(\d+)", spec).groups()
    )
    assert floor >= (2, 0, 0), spec
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (locked,) = [p for p in lock["package"] if p["name"] == "livingproof-sim"]
    assert tuple(int(x) for x in locked["version"].split(".")[:3]) >= (2, 0, 0)


@pytest.mark.parametrize("name", ["livingproof-sim", "livingproof-robot"])
def test_the_released_closed_loop_contracts_are_the_floor_and_the_lock(name):
    import re
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    (spec,) = [d for d in project["project"]["dependencies"] if d.startswith(name)]
    floor = tuple(int(x) for x in re.fullmatch(rf"{name}>=(\d+)\.(\d+)\.(\d+)", spec).groups())
    assert floor >= (1, 3, 0), spec  # ControlledSimulator and ControllableRobot are 1.3.0
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (locked,) = [p for p in lock["package"] if p["name"] == name]
    assert tuple(int(x) for x in locked["version"].split(".")[:3]) >= (1, 3, 0)


# --- evaluator stop ---------------------------------------------------------------------------

STOP_REASON = "hallway.stays-upright"
STOP_DETAIL = "tipped"
RUN_JSON_KEYS = {
    "format",
    "id",
    "trial",
    "verdict",
    "started_at",
    "provenance",
    "evaluators",
    "artifacts",
}


def _spy(ticks: list[int], *, stop_at: int | None):
    from livingproof_sim.stop import StopRequest

    def request(tick, _sensors):
        ticks.append(tick)
        if stop_at is not None and tick == stop_at:
            return StopRequest(reason=STOP_REASON, tick=stop_at, detail=STOP_DETAIL)
        return None

    return request


def _arm(monkeypatch, ticks: list[int], *, stop_at: int | None) -> None:
    monkeypatch.setattr("livingproof_verifier.runner._request_stop", _spy(ticks, stop_at=stop_at))


def _mark_evaluator(workspace) -> Path:
    marker = workspace["dir"] / "evaluator-ran"
    source = workspace["dir"] / "mods" / "loop_eval.py"
    source.write_text(
        source.read_text(encoding="utf-8") + f"\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    return marker


def _stop_file(outcome) -> dict:
    (artifact,) = [item for item in outcome.result["artifacts"] if item["role"] == "stop-record"]
    path = outcome.result_path.parent / artifact["path"]
    data = path.read_bytes()
    assert artifact["path"] == "stop.json"
    assert artifact["media_type"] == "application/json"
    assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    return json.loads(data)


def test_a_stop_on_tick_3_of_10_is_a_mission_failure(workspace, plugins, monkeypatch):
    ticks: list[int] = []
    _arm(monkeypatch, ticks, stop_at=3)
    marker = _mark_evaluator(workspace)
    outcome = _run(workspace, "ctl", "mock", duration_s=0.2)
    record = _stop_file(outcome)
    assert outcome.verdict == "FAIL"
    assert record == {
        "outcome": "mission-failure",
        "planned_steps": 10,
        "control_calls": 3,
        "stop": {"reason": STOP_REASON, "tick": 3, "detail": STOP_DETAIL},
        "error": None,
    }
    assert set(outcome.result) == RUN_JSON_KEYS
    assert outcome.result["evaluators"] == []
    assert ticks == [1, 2, 3]
    assert len(plugins["ctl"].CALLS) == 2
    assert not marker.exists()
    (manifest_artifact,) = [
        item for item in outcome.result["artifacts"] if item["role"] == "evidence-manifest"
    ]
    manifest_path = outcome.result_path.parent / manifest_artifact["path"]
    recorded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    trial = recorded_manifest["trial"]
    assert trial["name"] == outcome.result["trial"]["name"] == TRIAL
    assert trial["path"] == f"trials/{TRIAL}/trial.json"
    assert trial["outcome"] == "FAIL"
    trial_file = manifest_path.parent / trial["path"]
    assert trial["sha256"] == hashlib.sha256(trial_file.read_bytes()).hexdigest()
    trial_document = json.loads(trial_file.read_text(encoding="utf-8"))
    assert "end" not in trial_document
    assert "trial-01" not in json.dumps(recorded_manifest)
    verify_run(outcome.result_path.parent)
    assert_conforms(workspace["out"])


def test_a_mission_failure_whose_stop_fails_records_error(workspace, plugins, monkeypatch):
    _arm(monkeypatch, [], stop_at=3)
    monkeypatch.setenv("LOOP_SIM_STOP", "raise")
    marker = _mark_evaluator(workspace)
    _recorded_error(workspace, "ctl", "loop", "stop() failed: stop exploded", duration_s=0.2)
    assert len(plugins["ctl"].CALLS) == 2
    assert not marker.exists()


def test_mission_failure_exits_0_and_writes_the_run_folder(workspace, plugins, monkeypatch):
    _arm(monkeypatch, [], stop_at=3)
    result = _cli(_config(workspace, duration_s=0.2), workspace, "--robot", "ctl", "--sim", "mock")
    assert result.exit_code == 0, result.stderr
    assert "FAIL" in result.output
    assert len(plugins["ctl"].CALLS) == 2
    (run_json,) = workspace["out"].glob("runs/*/run.json")
    document = json.loads(run_json.read_text(encoding="utf-8"))
    assert document["verdict"] == "FAIL"
    assert (run_json.parent / "stop.json").is_file()


def test_a_simulator_that_swallows_the_stop_is_an_execution_error(workspace, plugins, monkeypatch):
    monkeypatch.setenv("LOOP_SIM_MODE", "swallow-stop")
    ticks: list[int] = []
    _arm(monkeypatch, ticks, stop_at=3)
    _recorded_error(
        workspace,
        "ctl",
        "loop",
        "returned instead of letting StopRequested propagate",
        duration_s=0.2,
    )
    assert ticks == [1, 2, 3]
    assert len(plugins["ctl"].CALLS) == 2
    assert len(plugins["loop"].CAUGHT) == 8
    assert set(plugins["loop"].CAUGHT) == {("StopRequested", 3, STOP_REASON)}


def test_a_simulator_that_continues_and_reraise_is_an_execution_error(
    workspace, plugins, monkeypatch
):
    monkeypatch.setenv("LOOP_SIM_MODE", "continue-reraise")
    ticks: list[int] = []
    _arm(monkeypatch, ticks, stop_at=3)
    _recorded_error(workspace, "ctl", "loop", "did not stop fully", duration_s=0.2)
    assert ticks == [1, 2, 3]
    assert len(plugins["ctl"].CALLS) == 2
    assert plugins["loop"].CAUGHT == [("StopRequested", 3, STOP_REASON)] * 8


def test_no_stop_keeps_todays_completed_closed_loop(workspace, plugins, monkeypatch):
    ticks: list[int] = []
    _arm(monkeypatch, ticks, stop_at=None)
    outcome = _run(workspace, "ctl", "mock", duration_s=0.2)
    assert outcome.verdict == "PASS"
    trial, trial_document = _manifest_trial(outcome.result_path.parent, outcome.result)
    assert trial["outcome"] == "PASS"
    assert trial_document["end"] == "time_limit"
    assert ticks == list(range(1, 11))
    assert len(plugins["ctl"].CALLS) == 10
    assert not any(item["role"] == "stop-record" for item in outcome.result["artifacts"])
    assert not (outcome.result_path.parent / "stop.json").exists()
    assert set(outcome.result) == RUN_JSON_KEYS
    verify_run(outcome.result_path.parent)


def test_swallowed_stop_exits_1_from_the_cli_and_records_error(workspace, plugins, monkeypatch):
    monkeypatch.setenv("LOOP_SIM_MODE", "swallow-stop")
    _arm(monkeypatch, [], stop_at=3)
    result = _cli(_config(workspace, duration_s=0.2), workspace, "--robot", "ctl", "--sim", "loop")
    assert result.exit_code == 1
    assert "returned instead of letting StopRequested propagate" in result.stderr
    _assert_error_recorded(workspace["out"], "returned instead of letting StopRequested propagate")


# --- docs -------------------------------------------------------------------------------------


def test_readme_and_help_document_the_closed_loop():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    help_text = CliRunner().invoke(verify, ["run", "--help"]).output
    assert "### Closed loop" in readme
    for needle in ("trial.duration_s", "trial.command", "run_with_robot", "robot_model"):
        assert needle in readme, needle
    for needle in ("trial.duration_s", "run_with_robot"):
        assert needle in help_text, needle
    for needle in ("stop.json", "stop-record", "mission failure"):
        assert needle in readme, needle
        assert needle in help_text, needle


# --- the livingproof-robot schemas (livingproof-robot#25) ------------------------------------


def _model(**change) -> RobotModel:
    fields = {
        "format": "mock",
        "path": "",
        "sha256": "0" * 64,
        "base_body": "base",
        "keyframe": None,
        "actuators": ("hip",),
        "sensors": (),
        "control_dt_s": 0.02,
    }
    return RobotModel(**{**fields, **change})


def test_a_command_key_the_robot_schema_does_not_know_is_refused_before_any_call(
    workspace, plugins
):
    with pytest.raises(VerificationExecutionError, match="'gait' was unexpected"):
        _run(workspace, "ctl", "loop", duration_s=1.0, command={"gait": "walk"})
    assert plugins["ctl"].CALLS == [] and plugins["ctl"].MODELS == []
    assert plugins["loop"].EVENTS == []
    assert not workspace["out"].exists()


def test_a_target_for_an_actuator_the_model_lacks_is_a_robot_failure():
    from livingproof_verifier.runner import DEFAULT_ROBOT_CALL_TIMEOUT_S, _ControlRecorder

    class Robot:
        def model(self):
            return _model()

        def control(self, sensors, command):
            return {"knee": 0.1}

    recorder = _ControlRecorder(Robot(), "ctl", DEFAULT_ROBOT_CALL_TIMEOUT_S)  # type: ignore[arg-type]
    with pytest.raises(RobotSchemaError, match="'knee' not among the model's actuators"):
        recorder.control({}, WALK)
    assert recorder.failure is not None and recorder.failure[0] == 1
    assert recorder.recorded == []


def test_a_model_the_robot_schema_rejects_is_refused_before_setup():
    from livingproof_sim import FakeSimulator

    from livingproof_verifier.runner import DEFAULT_ROBOT_CALL_TIMEOUT_S, _plan_closed_loop

    class Robot:
        def capabilities(self):
            return []

        def apply(self, inputs):
            return None

        def observe(self):
            return None

        def model(self):
            return _model(sha256="not-a-digest")

        def control(self, sensors, command):
            return {}

    with pytest.raises(VerificationExecutionError, match=r"robot_model\['sha256'\]"):
        _plan_closed_loop(1.0, {}, FakeSimulator(), Robot(), "ctl", DEFAULT_ROBOT_CALL_TIMEOUT_S)


def test_an_observation_the_robot_schema_rejects_is_refused():
    from livingproof_robot import FakeRobot, RobotObservation

    from livingproof_verifier.runner import DEFAULT_ROBOT_CALL_TIMEOUT_S, _drive_robot

    robot = FakeRobot()
    robot.observe = lambda: RobotObservation(time_s=0.0, values={"pose": [0.0]})  # type: ignore[method-assign]
    with pytest.raises(VerificationExecutionError, match="'pose' was unexpected"):
        _drive_robot(robot, "mock", DEFAULT_ROBOT_CALL_TIMEOUT_S)


# The verifier checks what it hands the simulator against livingproof-sim's schemas, before any
# simulator call (livingproof-sim#30). The simulator checks on entry too; both ends validate.


def _assert_refused_up_front(workspace, plugins, sim, key):
    """The run failed with the schema error as its cause, and the simulator was never called."""
    with pytest.raises(VerificationExecutionError) as excinfo:
        _run(workspace, "ctl", sim, duration_s=1.0)
    cause = excinfo.value.__cause__
    assert isinstance(cause, ContractValidationError)
    assert (cause.key, cause.unknown) == (key, True)
    assert plugins[sim].EVENTS == []
    assert plugins[sim].SETUP == []
    assert not workspace["out"].exists()


@pytest.mark.parametrize(
    ("setup_key", "key"), [("bogus", "bogus"), ("media-dir", "media-dir")], ids=["bogus", "typo"]
)
def test_an_unknown_setup_key_is_refused_before_the_simulator_is_called(
    workspace, plugins, monkeypatch, setup_key, key
):
    run_trial = verifier_runner._run_trial

    def add_key(sim, sim_name, setup_config, *rest, **kwargs):
        return run_trial(sim, sim_name, {**setup_config, setup_key: 1}, *rest, **kwargs)

    monkeypatch.setattr(verifier_runner, "_run_trial", add_key)
    _assert_refused_up_front(workspace, plugins, "loop", key)


def test_an_unknown_trial_key_is_refused_before_the_simulator_is_called(
    workspace, plugins, monkeypatch
):
    trial = verifier_runner._ClosedLoop.trial
    monkeypatch.setattr(
        verifier_runner._ClosedLoop, "trial", lambda self, name: {**trial(self, name), "bogus": 1}
    )
    _assert_refused_up_front(workspace, plugins, "loop", "bogus")


def test_a_setup_config_missing_a_required_key_is_refused_without_a_simulator_call(
    workspace, plugins, monkeypatch
):
    run_trial = verifier_runner._run_trial

    def drop_world(sim, sim_name, setup_config, *rest, **kwargs):
        without = {k: v for k, v in setup_config.items() if k != "world"}
        return run_trial(sim, sim_name, without, *rest, **kwargs)

    monkeypatch.setattr(verifier_runner, "_run_trial", drop_world)
    with pytest.raises(VerificationExecutionError) as excinfo:
        _run(workspace, "ctl", "open", duration_s=1.0)
    assert isinstance(excinfo.value.__cause__, ContractValidationError)
    assert excinfo.value.__cause__.key == "world"
    assert plugins["open"].EVENTS == []


def test_a_normal_run_hands_both_checks_what_it_always_sent(workspace, plugins):
    """Open loop and closed loop both pass: nothing the verifier itself sent is refused."""
    _run(workspace, "ctl", "loop", duration_s=1.0)
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    _run(workspace, None, "open")
    assert plugins["open"].EVENTS == ["setup", "run", "stop"]


# A real robot plugin whose model().to_config() gives actuators and sensors as tuples, which
# livingproof-robot's validate_model accepts. On main the verifier handed it to a simulator that
# does not validate and it ran; it must keep running, with the simulator getting JSON arrays.
assert "return RobotModel(" in CTL_ROBOT
TUPLE_ROBOT = CTL_ROBOT.replace("return RobotModel(", "return TupleModel(", 1).replace(
    "CALLS = []\n",
    "CALLS = []\n\n\nclass TupleModel(RobotModel):\n"
    "    def to_config(self):\n"
    "        config = super().to_config()\n"
    "        return {**config, 'actuators': tuple(config['actuators']),"
    " 'sensors': tuple(config['sensors'])}\n",
    1,
)


def test_a_robot_whose_model_config_has_tuples_still_runs_and_the_simulator_gets_lists(
    workspace, plugins, tmp_path, monkeypatch
):
    tup = _plugin(tmp_path / "p5", monkeypatch, "robots", "tup", "tup_robot", TUPLE_ROBOT)
    raw = tup.CtlRobot().model().to_config()
    assert (raw["actuators"], raw["sensors"]) == (("hip", "knee"), ("imu",))  # a real tuple model
    outcome = _run(workspace, "tup", "loop", duration_s=1.0)
    assert outcome.verdict == "PASS"
    assert plugins["loop"].EVENTS == ["setup", "run_with_robot", "stop"]
    (config,) = plugins["loop"].SETUP
    model = config["robot_model"]
    assert type(model["actuators"]) is list and model["actuators"] == ["hip", "knee"]
    assert type(model["sensors"]) is list and model["sensors"] == ["imu"]
    assert {k: v for k, v in model.items() if k not in ("actuators", "sensors")} == {
        k: v for k, v in raw.items() if k not in ("actuators", "sensors")
    }
    assert len(tup.CALLS) == 50


def test_a_refusal_reaches_the_cli_as_an_error_line_and_exit_1(workspace, plugins, monkeypatch):
    """Only the VerificationExecutionError wrap is turned into the CLI's Error line and exit 1."""
    run_trial = verifier_runner._run_trial

    def add_key(sim, sim_name, setup_config, *rest, **kwargs):
        return run_trial(sim, sim_name, {**setup_config, "bogus": 1}, *rest, **kwargs)

    monkeypatch.setattr(verifier_runner, "_run_trial", add_key)
    config = _config(workspace, duration_s=1.0)
    result = _cli(config, workspace, "--robot", "ctl", "--sim", "loop")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # a ClickException, not a traceback
    assert plugins["loop"].EVENTS == []


@pytest.mark.parametrize(
    ("what", "setup_config", "trial", "key"),
    [
        ("setup", {"trial": TRIAL, "robot": None}, {"name": TRIAL}, "world"),
        (
            "setup",
            {"trial": TRIAL, "world": None, "robot": None, "media-dir": "x"},
            {"name": TRIAL},
            "media-dir",
        ),
        (
            "trial",
            {"trial": TRIAL, "world": WORLD, "robot": None},
            {"name": TRIAL, "bogus": 1},
            "bogus",
        ),
    ],
    ids=["missing-world", "typo-media-dir", "unknown-trial-key"],
)
def test_real_invalid_documents_are_wrapped_with_the_schema_error_as_cause(
    what, setup_config, trial, key
):
    with pytest.raises(VerificationExecutionError) as excinfo:
        verifier_runner._check_sim_contract("loop", setup_config, trial)
    assert type(excinfo.value.__cause__) is ContractValidationError
    assert excinfo.value.__cause__.key == key
