# SPDX-License-Identifier: Apache-2.0
"""A scenario's limits, command and time limit are resolved and recorded in the run evidence (#65).

``--scenario walk-hallway@0.3.0`` (or ``trial.scenario``) is resolved from the scenario spec the
``livingproof-scenario-parameters`` package ships, the ``trial.world`` document and the robot and
configuration profile files. The fixtures are the open hallway and the Unitree G1's profiles.
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import re
import shutil
import sys
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from jsonschema import Draft202012Validator
from livingproof_results import assert_conforms, verify_run
from referencing import Registry, Resource

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    MissingScenarioError,
    VerificationExecutionError,
    WorldDocumentError,
    run_verification,
)
from livingproof_verifier.scenario import ScenarioError, resolve_scenario

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RCS = FIXTURES / "rcs"
SCENARIO = "walk-hallway@0.3.0"
TRIAL = "hallway"
WALK = {"velocity_command": [0.5, 0, 0]}

EVALUATOR = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
Path(__file__).with_name("received.json").write_text(
    args.manifest.read_text(encoding="utf-8"), encoding="utf-8"
)
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""

# A controlled simulator that records what it was given and calls control() every period.
SPY_SIM = textwrap.dedent(
    """\
    import json
    import os

    from livingproof_sim import SimulationObservation


    # The bounded world checks the base position each tick; the origin is inside it.
    AT_ORIGIN = {"base_pose": {"position": [0.0, 0.0, 0.0]}}


    class SpySimulator:
        def _log(self, event, payload=None):
            with open(os.environ["SPY_LOG"], "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"event": event, "payload": payload}) + "\\n")

        def setup(self, config):
            self._log("setup", config)

        def run(self, trial):
            self._log("run", trial)
            return [SimulationObservation(step=0, time_s=0.0, values=AT_ORIGIN)]

        def run_with_robot(self, trial, robot):
            self._log("run_with_robot", trial)
            dt = robot.model().control_dt_s
            observations = [SimulationObservation(step=0, time_s=0.0, values=AT_ORIGIN)]
            for tick in range(1, trial["steps"] + 1):
                robot.control(AT_ORIGIN, dict(trial["command"]))
                observations.append(
                    SimulationObservation(step=tick, time_s=tick * dt, values=AT_ORIGIN)
                )
            return observations

        def stop(self):
            self._log("stop")


    def build():
        return SpySimulator()
    """
)


def _runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _install_spy(tmp_path: Path, monkeypatch) -> Path:
    plugin = tmp_path / "spy-plugin"
    dist = plugin / "spy_sim-0.0.1.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: spy-sim\nVersion: 0.0.1\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text("[livingproof.sims]\nspy = spy_sim:build\n", "utf-8")
    (plugin / "spy_sim.py").write_text(SPY_SIM, encoding="utf-8")
    (plugin / "scenario_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.syspath_prepend(str(plugin))
    monkeypatch.setenv("PYTHONPATH", str(plugin))
    sys.modules.pop("spy_sim", None)
    log = tmp_path / "spy.log"
    monkeypatch.setenv("SPY_LOG", str(log))
    return log


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A config directory with the fixture world and profiles, and the spy simulator."""
    log = _install_spy(tmp_path, monkeypatch)
    folder = tmp_path / "config"
    folder.mkdir()
    for name in ("hallway-open", "robot-profile", "configuration-profile"):
        source = "hallway-open-0.9.0" if name == "hallway-open" else name
        shutil.copy(FIXTURES / "scenario" / f"{source}.json", folder / f"{name}.json")
    (folder / "eval.json").write_text(
        json.dumps(
            {
                "id": "scenario-eval",
                "grading": "robot",
                "entrypoint": {"module": "scenario_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    return {"dir": folder, "out": tmp_path / "out", "log": log, "plugin": tmp_path / "spy-plugin"}


def _config(workspace, **trial) -> Path:
    base = {
        "name": TRIAL,
        "world": {"document": "hallway-open.json"},
        "robot_profile": "robot-profile.json",
        "configuration_profile": "configuration-profile.json",
    }
    path = workspace["dir"] / "config.json"
    path.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {**base, **trial},
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(workspace, *, scenario=SCENARIO, robot="mock", sim="spy", **trial):
    return run_verification(
        _config(workspace, **trial),
        workspace["out"],
        robot=robot,
        sim=sim,
        scenario=scenario,
    )


def _events(workspace) -> dict[str, dict]:
    log = workspace["log"]
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return {item["event"]: item["payload"] for item in map(json.loads, lines)}


def _recorded_manifest(outcome) -> dict:
    (path,) = outcome.result_path.parent.glob("evidence-manifest/manifest.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _document(name: str) -> dict:
    source = "hallway-open-0.9.0" if name == "hallway-open" else name
    return json.loads((FIXTURES / "scenario" / f"{source}.json").read_text(encoding="utf-8"))


def _resolve(*, world=None, robot=None, configuration=None, ref=SCENARIO):
    world_document = _document("hallway-open") if world is None else world
    return resolve_scenario(
        ref,
        world={"spec": world_document, "sha256": "0" * 64},
        robot_profile=_document("robot-profile") if robot is None else robot,
        configuration_profile=(
            _document("configuration-profile") if configuration is None else configuration
        ),
    )


# --- the resolution -------------------------------------------------------------------------


def test_supported_hallway_fixture_matches_the_released_world():
    from livingproof_worlds import world_bytes

    # Keep the earlier 0.2.0 floor-edge fixture for contract tests, and check
    # the newer scenario's exact world bytes rather than relabeling the old one.
    fixture = FIXTURES / "scenario" / "hallway-open-0.9.0.json"
    assert fixture.read_bytes() == world_bytes("hallway-open", "0.9.0")


def test_walk_hallway_resolves_the_limits_the_issue_states():
    resolved = _resolve()
    assert resolved.time_limit_s == 27.0  # 2 x 5.5 m / 0.5 m/s + 5 s
    assert resolved.command == WALK
    assert resolved.parameters == {
        "command_speed": 0.5,
        "wall_clearance": 0.05,
        "route_length": 5.5,
        "clear_width": 1.5,
        "robot_width": 0.52,
        "robot_class": "humanoid",
        "fall_base_height": 0.5,
        "time_limit": 27.0,
        "lateral_limit": 0.49,
        "exit_segment": 0.75,
        "fall_height": 0.5,
        "fits_width": True,
    }
    assert resolved.world["id"] == "hallway-open"
    assert resolved.world["version"] == "0.9.0"


def test_limits_follow_the_robot_profile_the_world_and_the_configuration():
    robot = _document("robot-profile")
    robot["dimensions"]["width"]["value"] = 0.8
    configuration = _document("configuration-profile")
    configuration["locomotion"]["fall_base_height"]["value"] = 0.3
    world = _document("hallway-open")
    world["dimensions"]["clear_width"] = 2.0
    resolved = _resolve(world=world, robot=robot, configuration=configuration)
    assert resolved.parameters["lateral_limit"] == 0.6  # 2.0 / 2 - 0.8 / 2
    assert resolved.parameters["exit_segment"] == 1.0
    assert resolved.parameters["fall_height"] == 0.3
    assert resolved.parameters["fits_width"] is True
    robot["dimensions"]["width"]["value"] = 1.95  # 1.95 + 2 x 0.05 m > 2.0 m
    assert _resolve(world=world, robot=robot).parameters["fits_width"] is False


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        ("walk-hallway", "must look like <id>@"),
        ("no-such-scenario@0.1.0", "unknown scenario 'no-such-scenario'; installed scenarios: "),
        ("walk-hallway@9.9.9", "installed at revision 0.3.0, not 9.9.9"),
        ("../walk-hallway@0.3.0", "must look like <id>@"),
    ],
)
def test_an_unknown_scenario_or_revision_is_refused(ref, message):
    with pytest.raises(ScenarioError, match=message):
        _resolve(ref=ref)


def test_a_world_the_scenario_is_not_for_is_refused():
    world = _document("hallway-open")
    world["id"] = "hallway-other"
    with pytest.raises(ScenarioError, match="is for world hallway-open 0.9.0, not hallway-other"):
        _resolve(world=world)


@pytest.mark.parametrize(
    ("missing", "found"),
    [
        ("content_version", "not hallway-open (no content_version)"),
        ("id", "not (no id) 0.9.0"),
    ],
)
def test_a_world_document_missing_its_id_or_content_version_is_named_not_none(missing, found):
    world = _document("hallway-open")
    del world[missing]
    with pytest.raises(ScenarioError) as raised:
        _resolve(world=world)
    message = str(raised.value)
    assert message.endswith(f"is for world hallway-open 0.9.0, {found}")
    assert "None" not in message


@pytest.mark.parametrize(
    ("missing", "setting"),
    [
        ("world", "trial.world.document"),
        ("robot-profile", "trial.robot_profile"),
        ("configuration-profile", "trial.configuration_profile"),
    ],
)
def test_a_document_the_spec_reads_must_be_supplied(missing, setting):
    documents = {
        "world": {"spec": _document("hallway-open"), "sha256": "0" * 64},
        "robot-profile": _document("robot-profile"),
        "configuration-profile": _document("configuration-profile"),
    }
    documents[missing] = None
    with pytest.raises(ScenarioError, match=f"set {setting}"):
        resolve_scenario(
            SCENARIO,
            world=documents["world"],
            robot_profile=documents["robot-profile"],
            configuration_profile=documents["configuration-profile"],
        )


def test_an_input_the_spec_cannot_resolve_is_refused():
    robot = _document("robot-profile")
    robot["dimensions"]["width"]["unit"] = "cm"
    with pytest.raises(ScenarioError, match="robot_width has unit"):
        _resolve(robot=robot)
    robot = _document("robot-profile")
    robot["class"] = "hexapod"
    with pytest.raises(ScenarioError, match="no wall_clearance for robot_class"):
        _resolve(robot=robot)


def _alias_spec(
    *,
    parameter_value=30,
    parameter_unit: str = "deg",
    limit_unit: str = "deg",
    limit_expression=None,
    limit_round: dict | None = None,
    extra_input: dict | None = None,
    extra_limit: dict | None = None,
    extra_precondition: dict | None = None,
) -> dict:
    """Minimal spec mirroring v0.2 round-trip identity-alias limits on hallway-open 0.9.0."""
    turn_limit: dict = {
        "unit": limit_unit,
        "expression": (
            {"parameter": "turn_tolerance_deg"} if limit_expression is None else limit_expression
        ),
    }
    if limit_round is not None:
        turn_limit["round"] = limit_round
    spec = {
        "format": "livingproof-scenario-parameters/0.2",
        "scenario": {"id": "alias-demo", "revision": "0.1.0"},
        "world": {"id": "hallway-open", "content_version": "0.9.0"},
        "places": {"start": "spawn-entrance", "route": "passage-centreline"},
        "parameters": {
            "command_speed": {"value": 0.5, "unit": "m/s"},
            "turn_tolerance_deg": {"value": parameter_value, "unit": parameter_unit},
            "min_forward_fraction": {"value": 0.8, "unit": "1"},
            "movement_deadband": {"value": 0.005, "unit": "m"},
        },
        "inputs": {
            "route_length": {
                "kind": "quantity",
                "unit": "m",
                "source": "world",
                "rule": "route-length-from-start-to-exit",
            },
        },
        "limits": {
            "time_limit": {
                "unit": "s",
                "expression": {
                    "op": "add",
                    "args": [
                        {
                            "op": "div",
                            "args": [
                                {"op": "mul", "args": [4, {"input": "route_length"}]},
                                {"parameter": "command_speed"},
                            ],
                        },
                        10,
                    ],
                },
            },
            "turn_tolerance_deg": turn_limit,
            "min_forward_fraction": {
                "unit": "1",
                "expression": {"parameter": "min_forward_fraction"},
            },
            "movement_deadband": {
                "unit": "m",
                "expression": {"parameter": "movement_deadband"},
            },
        },
        "preconditions": {},
    }
    if extra_input:
        spec["inputs"].update(extra_input)
    if extra_limit:
        spec["limits"].update(extra_limit)
    if extra_precondition:
        spec["preconditions"].update(extra_precondition)
    return spec


def test_identity_alias_limits_sharing_parameter_names_resolve_once(monkeypatch):
    spec = _alias_spec()
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    resolved = _resolve(ref="alias-demo@0.1.0")
    assert resolved.time_limit_s == 54.0
    assert resolved.command == {}
    assert resolved.exit is None
    assert resolved.start == "spawn-entrance"
    assert resolved.parameters == {
        "command_speed": 0.5,
        "turn_tolerance_deg": 30,
        "min_forward_fraction": 0.8,
        "movement_deadband": 0.005,
        "route_length": 5.5,
        "time_limit": 54.0,
    }
    assert type(resolved.parameters["turn_tolerance_deg"]) is int
    assert type(resolved.parameters["min_forward_fraction"]) is float


def test_identity_alias_preserves_parameter_float_and_supports_by_table(monkeypatch):
    spec = _alias_spec(parameter_value=30.0)
    spec["inputs"]["robot_class"] = {
        "kind": "category",
        "source": "robot-profile",
        "path": "class",
    }
    spec["parameters"]["wall_clearance"] = {
        "by": "robot_class",
        "unit": "m",
        "values": {"humanoid": 0.05, "quadruped": 0.1},
    }
    spec["limits"]["wall_clearance"] = {
        "unit": "m",
        "expression": {"parameter": "wall_clearance"},
    }
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    resolved = _resolve(ref="alias-demo@0.1.0")
    assert resolved.parameters["turn_tolerance_deg"] == 30.0
    assert type(resolved.parameters["turn_tolerance_deg"]) is float
    assert resolved.parameters["wall_clearance"] == 0.05


def test_alias_limit_with_non_identity_expression_is_refused(monkeypatch):
    spec = _alias_spec(
        parameter_value=30,
        limit_expression={"op": "div", "args": [{"parameter": "turn_tolerance_deg"}, 1.0]},
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=r"uses the name 'turn_tolerance_deg' twice \(parameters and limits\)",
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_alias_limit_with_different_unit_is_refused(monkeypatch):
    spec = _alias_spec(parameter_value=30, parameter_unit="deg", limit_unit="m")
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=(
            r"uses the name 'turn_tolerance_deg' twice with different units: "
            r"parameters='deg', limits='m'"
        ),
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_alias_limit_with_rounding_mismatch_is_refused(monkeypatch):
    spec = _alias_spec(
        parameter_value=30.12345,
        limit_round={"decimals": 4, "mode": "half-even-binary"},
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=(
            r"uses the name 'turn_tolerance_deg' twice with different values: "
            r"parameters=30\.12345, limits=30\.1234"
        ),
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_parameters_and_inputs_collision_is_still_refused(monkeypatch):
    spec = _alias_spec(
        extra_input={
            "turn_tolerance_deg": {
                "kind": "quantity",
                "unit": "deg",
                "source": "world",
                "rule": "route-length-from-start-to-exit",
            }
        }
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=r"uses the name 'turn_tolerance_deg' twice \(parameters and inputs\)",
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_inputs_and_limits_collision_is_still_refused(monkeypatch):
    spec = _alias_spec(
        extra_limit={
            "route_length": {"unit": "m", "expression": {"input": "route_length"}},
        }
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=r"uses the name 'route_length' twice \(inputs and limits\)",
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_parameters_and_preconditions_collision_is_still_refused(monkeypatch):
    spec = _alias_spec(
        extra_precondition={
            "turn_tolerance_deg": {
                "condition": {"op": "le", "args": [0, {"parameter": "turn_tolerance_deg"}]},
                "formula": "0 <= turn_tolerance_deg",
            }
        }
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=r"uses the name 'turn_tolerance_deg' twice \(parameters and preconditions\)",
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_limits_and_preconditions_collision_is_still_refused(monkeypatch):
    spec = _alias_spec(
        extra_precondition={
            "time_limit": {
                "condition": {"op": "le", "args": [0, {"parameter": "command_speed"}]},
                "formula": "0 <= command_speed",
            }
        }
    )
    monkeypatch.setattr("livingproof_verifier.scenario.load_spec", lambda _ref: spec)
    with pytest.raises(
        ScenarioError,
        match=r"uses the name 'time_limit' twice \(limits and preconditions\)",
    ):
        _resolve(ref="alias-demo@0.1.0")


def test_merge_rejects_bool_vs_int_and_non_finite_values():
    from livingproof_verifier.scenario import _merge_resolved_parameters

    spec = {
        "parameters": {"turn_tolerance_deg": {"value": True, "unit": "deg"}},
        "limits": {
            "turn_tolerance_deg": {
                "unit": "deg",
                "expression": {"parameter": "turn_tolerance_deg"},
            }
        },
    }
    with pytest.raises(
        ScenarioError,
        match=r"different values: parameters=True, limits=1",
    ):
        _merge_resolved_parameters(
            "alias-demo@0.1.0",
            spec,
            {"turn_tolerance_deg": True},
            {"inputs": {}, "limits": {"turn_tolerance_deg": 1}, "preconditions": {}},
        )
    for bad in (float("nan"), float("inf")):
        with pytest.raises(ScenarioError, match=r"non-finite values"):
            _merge_resolved_parameters(
                "alias-demo@0.1.0",
                spec,
                {"turn_tolerance_deg": bad},
                {"inputs": {}, "limits": {"turn_tolerance_deg": bad}, "preconditions": {}},
            )


def test_same_value_helper_strict_types_and_non_finite():
    from enum import IntEnum

    from livingproof_verifier.scenario import _same_value

    class Code(IntEnum):
        ONE = 1

    assert _same_value(30, 30) is True
    assert _same_value(30, 30.0) is True
    assert _same_value(0.8, 0.8) is True
    assert _same_value(True, 1) is False
    assert _same_value(False, 0) is False
    assert _same_value(True, True) is True
    assert _same_value(Code.ONE, 1) is False
    assert _same_value(float("nan"), float("nan")) is False
    assert _same_value(float("inf"), float("inf")) is False
    assert _same_value(30, "30") is False


# --- a run ----------------------------------------------------------------------------------


def test_the_spec_gives_the_trial_its_command_and_time_limit(workspace):
    outcome = _run(workspace)
    events = _events(workspace)
    assert events["run_with_robot"] == {"name": TRIAL, "steps": 1350, "command": WALK}
    world = events["setup"]["world"]
    assert world["spec"]["id"] == "hallway-open"
    recorded = _recorded_manifest(outcome)
    assert recorded["scenario"] == SCENARIO
    assert recorded["parameters"]["time_limit"] == 27.0
    assert recorded["parameters"]["lateral_limit"] == 0.49
    assert recorded["parameters"]["fall_height"] == 0.5
    assert recorded["world"] == {
        "id": "hallway-open",
        "version": "0.9.0",
        "sha256": world["sha256"],
    }
    assert recorded["id"] == TRIAL
    assert recorded["trial"]["name"] == TRIAL
    verify_run(outcome.result_path.parent)
    assert_conforms(workspace["out"])


def _copies(outcome) -> dict[str, dict]:
    """The listed scenario spec, description, and world copies, by role."""
    found = {}
    for item in outcome.result["artifacts"]:
        if item["role"] in ("x-scenario-spec", "x-scenario-description", "x-world"):
            found[item["role"]] = item
    return found


def _catalog_spec_sha256() -> str:
    from importlib.resources import files

    path = files("livingproof_scenario_parameters").joinpath(
        "scenarios", "walk-hallway", "parameters.json"
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _catalog_description_sha256() -> str:
    from importlib.resources import files

    path = files("livingproof_scenario_parameters").joinpath(
        "scenarios", "walk-hallway", "description.json"
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_scenario_spec_and_the_world_are_copied_into_the_run(workspace):
    outcome = _run(workspace)
    copies = _copies(outcome)
    folder = outcome.result_path.parent
    world_source = workspace["dir"] / "hallway-open.json"
    expected = {
        "x-scenario-spec": (
            "scenario/parameters.json",
            _catalog_spec_sha256(),
        ),
        "x-scenario-description": (
            "scenario/description.json",
            _catalog_description_sha256(),
        ),
        "x-world": (
            "world/world.json",
            hashlib.sha256(world_source.read_bytes()).hexdigest(),
        ),
    }
    assert set(copies) == set(expected)
    for role, (path, digest) in expected.items():
        assert copies[role]["path"] == path
        assert copies[role]["sha256"] == digest
        assert copies[role]["producer"] == "verifier"
        assert hashlib.sha256((folder / path).read_bytes()).hexdigest() == digest
    assert copies["x-scenario-description"]["title"] == "Scenario description"
    assert (folder / expected["x-world"][0]).read_bytes() == world_source.read_bytes()
    verify_run(folder)
    assert_conforms(workspace["out"])


def test_a_run_without_a_scenario_has_no_scenario_spec_copy(workspace):
    outcome = _run(workspace, scenario=None)
    assert set(_copies(outcome)) == {"x-world"}


def test_a_run_without_a_simulator_still_copies_what_its_scenario_read(workspace):
    outcome = _run(workspace, sim="")
    assert set(_copies(outcome)) == {"x-scenario-spec", "x-scenario-description", "x-world"}
    verify_run(outcome.result_path.parent)


def test_a_world_document_nothing_read_is_not_copied(workspace):
    outcome = _run(workspace, scenario=None, sim="")
    assert _copies(outcome) == {}


def test_a_scenario_without_a_description_file_still_succeeds(workspace, monkeypatch):
    monkeypatch.setattr("livingproof_verifier.runner.description_bytes", lambda _ref: None)
    outcome = _run(workspace)
    copies = _copies(outcome)
    folder = outcome.result_path.parent
    assert set(copies) == {"x-scenario-spec", "x-world"}
    assert not (folder / "scenario" / "description.json").exists()
    verify_run(folder)
    assert_conforms(workspace["out"])


def test_description_bytes_reads_present_file_and_returns_none_when_absent(tmp_path, monkeypatch):
    from livingproof_verifier.scenario import description_bytes

    present = tmp_path / "with-desc"
    present.mkdir()
    (present / "parameters.json").write_text("{}", encoding="utf-8")
    (present / "description.json").write_bytes(b'{"format":"test"}')
    monkeypatch.setattr("livingproof_verifier.scenario._scenario_dir", lambda _ref: present)
    assert description_bytes("walk-hallway@0.3.0") == b'{"format":"test"}'

    absent = tmp_path / "without-desc"
    absent.mkdir()
    (absent / "parameters.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("livingproof_verifier.scenario._scenario_dir", lambda _ref: absent)
    assert description_bytes("walk-hallway@0.3.0") is None


# --- run.json names the scenario and the world (#89 item 2) ---------------------------------

ROLE_OF = {"scenario": "x-scenario-spec", "world": "x-world"}


def _installed_run_schema_validator() -> Draft202012Validator:
    """The run.json schema of the installed livingproof-results, as it ships it."""
    from importlib.resources import files

    schema = json.loads(
        files("livingproof_results").joinpath("schema", "run.schema.json").read_text("utf-8")
    )
    return Draft202012Validator(schema)


def test_run_json_names_the_scenario_and_the_world(workspace):
    outcome = _run(workspace)
    world_source = workspace["dir"] / "hallway-open.json"
    assert outcome.result["scenario"] == {
        "id": "walk-hallway",
        "version": "0.3.0",
        "sha256": _catalog_spec_sha256(),
    }
    assert outcome.result["world"] == {
        "id": "hallway-open",
        "version": "0.9.0",
        "sha256": hashlib.sha256(world_source.read_bytes()).hexdigest(),
    }


def test_each_named_sha256_equals_its_artifact_entry(workspace):
    outcome = _run(workspace)
    copies = _copies(outcome)
    folder = outcome.result_path.parent
    for key, role in ROLE_OF.items():
        assert outcome.result[key]["sha256"] == copies[role]["sha256"], key
        digest = hashlib.sha256((folder / copies[role]["path"]).read_bytes()).hexdigest()
        assert outcome.result[key]["sha256"] == digest, key
    # The world is the one the scenario resolved against.
    assert outcome.result["world"] == _recorded_manifest(outcome)["world"]


def test_the_named_run_json_validates_through_the_installed_results_schema(workspace):
    # Needs livingproof-results>=3.2.0: older schemas refuse top-level scenario and world,
    # and older RunWriter.finish takes neither.
    outcome = _run(workspace)
    assert {"scenario", "world"} <= set(outcome.result)
    errors = list(_installed_run_schema_validator().iter_errors(outcome.result))
    assert errors == []
    verify_run(outcome.result_path.parent)
    assert_conforms(workspace["out"])


def test_a_run_with_a_scenario_and_no_simulator_names_both(workspace):
    outcome = _run(workspace, sim="")
    assert set(outcome.result) >= {"scenario", "world"}
    for key, role in ROLE_OF.items():
        assert outcome.result[key]["sha256"] == _copies(outcome)[role]["sha256"], key
    verify_run(outcome.result_path.parent)


def test_a_run_without_a_scenario_names_the_world_its_simulator_read(workspace):
    outcome = _run(workspace, scenario=None)
    assert "scenario" not in outcome.result
    assert outcome.result["world"] == {
        "id": "hallway-open",
        "version": "0.9.0",
        "sha256": _copies(outcome)["x-world"]["sha256"],
    }
    verify_run(outcome.result_path.parent)


def test_a_run_that_read_no_world_document_names_neither(workspace):
    outcome = _run(workspace, scenario=None, sim="")
    assert not {"scenario", "world"} & set(outcome.result)
    verify_run(outcome.result_path.parent)


def _unnamed_world(workspace, field, value):
    """Make the configured world document's ``field`` absent (``value`` None) or ``value``."""
    path = workspace["dir"] / "hallway-open.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    if value is None:
        del document[field]
    else:
        document[field] = value
    path.write_text(json.dumps(document), encoding="utf-8")


UNNAMED = [
    ("id", None),
    ("content_version", None),
    ("id", 7),
    ("content_version", ""),
]


@pytest.mark.parametrize("field, value", UNNAMED)
@pytest.mark.parametrize(
    "run", [{"scenario": None}, {"sim": ""}], ids=["simulator-only", "scenario-only"]
)
def test_a_world_document_that_does_not_name_itself_is_refused(workspace, field, value, run):
    _unnamed_world(workspace, field, value)
    with pytest.raises(WorldDocumentError) as caught:
        _run(workspace, **run)
    assert isinstance(caught.value, VerificationExecutionError)
    assert (caught.value.key, caught.value.field) == ("trial.world.document", field)
    assert not workspace["out"].exists()
    assert "setup" not in _events(workspace)


def test_an_unnamed_world_document_is_exit_1_with_nothing_written(workspace):
    _unnamed_world(workspace, "id", None)
    result = _invoke(workspace)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert not workspace["out"].exists()


def test_the_evaluator_reads_the_scenario_from_the_run_alone(workspace):
    outcome = _run(workspace)
    received = (workspace["plugin"] / "received.json").read_text(encoding="utf-8")
    assert json.loads(received) == _recorded_manifest(outcome)
    assert json.loads(received)["parameters"]["time_limit"] == 27.0


def test_the_configuration_overrides_the_scenarios_command_and_time_limit(workspace):
    outcome = _run(workspace, duration_s=2, command={"velocity_command": [0.1, 0, 0]})
    assert _events(workspace)["run_with_robot"] == {
        "name": TRIAL,
        "steps": 100,
        "command": {"velocity_command": [0.1, 0, 0]},
    }
    assert _recorded_manifest(outcome)["parameters"]["time_limit"] == 27.0


def test_the_scenario_is_recorded_without_a_simulator(workspace):
    outcome = _run(workspace, robot=None, sim=None)
    assert "setup" not in _events(workspace)
    recorded = _recorded_manifest(outcome)
    assert recorded["scenario"] == SCENARIO
    assert recorded["parameters"]["lateral_limit"] == 0.49
    assert "trial" not in recorded
    assert json.loads((workspace["plugin"] / "received.json").read_text("utf-8")) == recorded
    verify_run(outcome.result_path.parent)


def test_the_config_names_the_scenario_and_the_flag_beats_it(workspace):
    outcome = run_verification(
        _config(workspace, scenario=SCENARIO), workspace["out"], robot="mock", sim="spy"
    )
    assert _recorded_manifest(outcome)["scenario"] == SCENARIO
    # An empty value is unset (verify-action exports it empty), so the config's scenario stands.
    outcome = run_verification(
        _config(workspace, scenario=SCENARIO),
        workspace["out"],
        robot="mock",
        sim="spy",
        scenario="",
    )
    assert _recorded_manifest(outcome)["scenario"] == SCENARIO
    with pytest.raises(VerificationExecutionError, match="unknown scenario 'config-only'"):
        run_verification(
            _config(workspace, scenario="config-only@0.1.0"), workspace["out"], sim="spy"
        )
    flagged = run_verification(
        _config(workspace, scenario="config-only@0.1.0"),
        workspace["out"],
        robot="mock",
        sim="spy",
        scenario=SCENARIO,
    )
    assert _recorded_manifest(flagged)["scenario"] == SCENARIO


def test_no_scenario_records_no_scenario(workspace):
    outcome = run_verification(
        _config(workspace, duration_s=1), workspace["out"], robot="mock", sim="spy"
    )
    recorded = _recorded_manifest(outcome)
    assert not {"scenario", "parameters", "world"} & set(recorded)
    assert _events(workspace)["run_with_robot"]["command"] == {}


@pytest.mark.parametrize(
    ("trial", "message"),
    [
        (
            {"world": {"id": "hallway-open", "version": "0.1.0"}},
            "is for world hallway-open 0.9.0, not hallway-open 0.1.0",
        ),
        (
            {"world": {"id": "no-such-world", "version": "0.9.0"}},
            "unknown world no-such-world@0.9.0",
        ),
        ({"world": None}, "set trial.world.document"),
        ({"robot_profile": None}, "set trial.robot_profile"),
        ({"configuration_profile": "missing.json"}, "Configured configuration_profile not found"),
        ({"robot_profile": "eval.json"}, "cannot be resolved"),
    ],
)
def test_a_scenario_that_cannot_be_resolved_runs_nothing(workspace, trial, message):
    with pytest.raises(VerificationExecutionError, match=message):
        _run(workspace, **trial)
    assert not workspace["out"].exists()
    assert not workspace["log"].exists()


def test_the_configured_scenario_must_be_a_string(workspace):
    with pytest.raises(VerificationExecutionError, match="'trial.scenario' must be a string"):
        run_verification(_config(workspace, scenario=7), workspace["out"], sim="spy")
    assert not workspace["out"].exists()


def test_the_time_limit_must_fit_the_trial_duration_cap(workspace):
    world = json.loads((workspace["dir"] / "hallway-open.json").read_text("utf-8"))
    world["places"] = [
        {**place, "points": [[-3.0, 0.0, 0.0], [3000.0, 0.0, 0.0]]}
        if place["name"] == "passage-centreline"
        else place
        for place in world["places"]
    ]
    (workspace["dir"] / "hallway-open.json").write_text(json.dumps(world), encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="time limit of scenario"):
        _run(workspace)
    assert not workspace["log"].exists()


@pytest.mark.parametrize(
    "command",
    [{"gait": "walk"}, {"velocity_command": [float("nan"), 0, 0]}, {"velocity_command": [1, 0]}],
)
def test_a_scenario_command_the_robot_schema_refuses_runs_nothing(workspace, monkeypatch, command):
    # The configuration sets no command, so the scenario's is used. It is checked against the
    # livingproof-robot command schema before any call, like trial.command, instead of failing
    # at control() on tick 1 and recording the trial as ERROR.
    from livingproof_verifier import runner

    real = runner.resolve_scenario

    def resolve_with(*args, **kwargs):
        return dataclasses.replace(real(*args, **kwargs), command=command)

    monkeypatch.setattr(runner, "resolve_scenario", resolve_with)
    with pytest.raises(VerificationExecutionError, match=f"command of scenario {SCENARIO}"):
        _run(workspace)
    assert not workspace["out"].exists()
    assert not workspace["log"].exists()


# --- the command line -----------------------------------------------------------------------


def _invoke(workspace, *args, env=None):
    return _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(_config(workspace)),
            "--output",
            str(workspace["out"]),
            "--robot",
            "mock",
            "--sim",
            "spy",
            *args,
        ],
        env=env,
    )


def test_the_scenario_flag_and_its_environment_variable_are_wired(workspace):
    result = _invoke(workspace, "--scenario", SCENARIO)
    assert result.exit_code == 0, result.output
    assert "not wired" not in result.stderr
    assert _events(workspace)["run_with_robot"]["steps"] == 1350
    other = workspace["out"].parent / "out-env"
    result = _runner().invoke(
        verify,
        ["run", "--config", str(_config(workspace)), "--output", str(other), "--sim", "spy"],
        env={"LIVINGPROOF_VERIFIER_SCENARIO": SCENARIO},
    )
    assert result.exit_code == 0, result.output
    (run_json,) = other.glob("runs/*/run.json")
    assert run_json.is_file()


def test_the_scenario_flag_beats_its_environment_variable(workspace):
    result = _invoke(
        workspace, "--scenario", SCENARIO, env={"LIVINGPROOF_VERIFIER_SCENARIO": "env-only@1.0.0"}
    )
    assert result.exit_code == 0, result.output


def test_an_unresolvable_scenario_is_exit_1_with_nothing_written(workspace):
    result = _invoke(workspace, "--scenario", "walk-hallway@9.9.9")
    assert result.exit_code == 1
    assert "installed at revision 0.3.0, not 9.9.9" in result.stderr
    assert not workspace["out"].exists()


# --- the recorded fields meet the run manifest schema ---------------------------------------


def test_the_recorded_scenario_fields_meet_the_run_manifest_schema(workspace):
    schemas = [
        json.loads((RCS / name).read_text(encoding="utf-8"))
        for name in ("run-manifest.schema.json", "robot-profile.schema.json")
    ]
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas
    )
    recorded = _recorded_manifest(_run(workspace))
    for field in ("scenario", "parameters", "world"):
        validator = Draft202012Validator(
            {"$ref": f"{schemas[0]['$id']}#/properties/{field}"}, registry=registry
        )
        assert list(validator.iter_errors(recorded[field])) == [], field


# --- the scenario's start place ---------------------------------------------------------------


def test_the_scenarios_start_place_is_given_to_the_simulator_setup(workspace):
    _run(workspace)
    assert _events(workspace)["setup"]["start"] == "spawn-entrance"


def test_a_trial_without_a_scenario_gives_the_simulator_no_start_place(workspace):
    _run(workspace, scenario=None, duration_s=1, command=WALK)
    assert "start" not in _events(workspace)["setup"]


def test_the_start_place_passes_livingproof_sims_setup_check_with_its_mock(workspace):
    outcome = _run(workspace, sim="mock")
    assert outcome.result_path.is_file()


def _trial_names(outcome) -> tuple[str, str]:
    manifest = _recorded_manifest(outcome)
    return outcome.result["trial"]["name"], manifest["id"]


def test_a_config_without_trial_name_names_the_trial_after_its_inputs(workspace):
    outcome = _run(workspace, name=None)
    name, manifest_id = _trial_names(outcome)
    # The fixture config gives explicit profile files, which count as overrides.
    assert re.fullmatch(r"walk-hallway-mock-spy-x[0-9a-f]{8}", name)
    assert manifest_id == name
    assert "0.3.0" not in name


def test_the_same_inputs_give_the_same_name_and_an_override_gives_another(workspace):
    first = _trial_names(_run(workspace, name=None))[0]
    again = _trial_names(_run(workspace, name=None))[0]
    changed = _trial_names(_run(workspace, name=None, duration_s=5.0))[0]
    assert first == again
    assert changed != first


def test_a_configured_trial_name_is_kept_unchanged(workspace):
    outcome = _run(workspace, name="My Custom.Name")
    assert _trial_names(outcome) == ("My Custom.Name", "My Custom.Name")


def test_the_run_names_the_scenario_with_its_version_even_though_the_name_has_none(workspace):
    outcome = _run(workspace, name=None)
    assert outcome.result["scenario"]["id"] == "walk-hallway"
    assert outcome.result["scenario"]["version"] == "0.3.0"
    assert "0.3.0" not in outcome.result["trial"]["name"]


def test_no_trial_name_and_no_scenario_is_a_typed_refusal_with_nothing_written(workspace):
    with pytest.raises(MissingScenarioError) as refused:
        _run(workspace, name=None, scenario=None)
    assert isinstance(refused.value, VerificationExecutionError)
    assert refused.value.key == "trial.scenario"
    assert not workspace["out"].exists()
    assert _events(workspace) == {}


def test_a_trial_name_without_a_scenario_still_runs_as_before(workspace):
    outcome = _run(workspace, name="named-only", scenario=None)
    assert outcome.result["trial"]["name"] == "named-only"


# --- direct-command description and review instructions (#199) --------------------------------


def _artifacts_by_role(outcome, role: str) -> list[dict]:
    return [item for item in outcome.result["artifacts"] if item["role"] == role]


def test_direct_command_closed_loop_records_description_and_review_instructions(workspace):
    outcome = _run(
        workspace,
        name="drive-hallway-direct",
        scenario=None,
        duration_s=2.0,
        command={"velocity_command": [0.18, -0.0, 0.5]},
    )
    folder = outcome.result_path.parent
    assert "scenario" not in outcome.result
    assert _artifacts_by_role(outcome, "x-scenario-spec") == []

    (desc_entry,) = _artifacts_by_role(outcome, "x-scenario-description")
    assert desc_entry["path"] == "scenario/description.json"
    assert desc_entry["producer"] == "verifier"
    assert desc_entry["title"] == "Scenario description"
    desc_doc = json.loads((folder / desc_entry["path"]).read_text(encoding="utf-8"))
    assert desc_doc["format"] == "livingproof-direct-command-description/0.1"
    assert "scenario" not in desc_doc
    assert "world" not in desc_doc
    assert desc_doc["mission"]["title"] == "Direct command trial: drive-hallway-direct"
    assert "success_criteria" not in desc_doc["mission"]
    mission_text = desc_doc["mission"]["description"]
    assert "No named scenario was selected." in mission_text
    assert "drive-hallway-direct" in mission_text
    assert "velocity_command [0.18, 0, 0.5]" in mission_text
    assert "forward 0.18 m/s, sideways 0 m/s, turn rate 0.5 rad/s" in mission_text
    assert "Planned duration: 2 s." in mission_text
    assert "Planned closed-loop control: 100 calls at 0.02 s period." in mission_text
    assert "World: hallway-open@0.9.0." in mission_text
    assert "Robot: mock." in mission_text
    assert "Simulator: spy." in mission_text
    assert "not a measured speed or pass/fail criterion" in mission_text

    (guide_entry,) = _artifacts_by_role(outcome, "review-instructions")
    assert guide_entry["path"] == "review-instructions/direct-command.md"
    assert guide_entry["producer"] == "verifier"
    assert guide_entry["media_type"] == "text/markdown"
    assert guide_entry["title"] == "Direct-command review instructions"
    guide_text = (folder / guide_entry["path"]).read_text(encoding="utf-8")
    assert "# Review instructions for direct-command trial: drive-hallway-direct" in guide_text
    assert "velocity_command [0.18, 0, 0.5]" in guide_text
    assert "Planned duration: `2` s" in guide_text
    assert "Planned control loop: `100` calls at `0.02` s period" in guide_text
    assert "World: `hallway-open@0.9.0`" in guide_text
    assert "MCAP, when recorded" in guide_text
    assert "livingproof-evaluator-" not in guide_text
    assert "Run Integrity" not in guide_text
    assert "ai-agent" not in guide_text
    verify_run(folder)
    assert_conforms(workspace["out"])


def test_direct_command_closed_loop_with_empty_command_records_default_semantics(workspace):
    outcome = _run(workspace, name="hold-still", scenario=None, duration_s=1)
    folder = outcome.result_path.parent
    (desc_entry,) = _artifacts_by_role(outcome, "x-scenario-description")
    desc_doc = json.loads((folder / desc_entry["path"]).read_text(encoding="utf-8"))
    assert "empty command ({}" in desc_doc["mission"]["description"]
    assert "[0, 0, 0]" in desc_doc["mission"]["description"]
    (guide_entry,) = _artifacts_by_role(outcome, "review-instructions")
    guide_text = (folder / guide_entry["path"]).read_text(encoding="utf-8")
    assert "Planned control loop: `50` calls at `0.02` s period" in guide_text
    verify_run(folder)
    assert_conforms(workspace["out"])


def test_open_loop_run_with_command_does_not_record_direct_command_context(workspace):
    outcome = _run(
        workspace,
        name="open-loop-cmd",
        scenario=None,
        command={"velocity_command": [0.2, 0.0, 0.0]},
    )
    assert _artifacts_by_role(outcome, "x-scenario-description") == []
    assert _artifacts_by_role(outcome, "review-instructions") == []
    verify_run(outcome.result_path.parent)
    assert_conforms(workspace["out"])


def test_open_loop_run_without_robot_does_not_record_direct_command_context(workspace):
    outcome = _run(
        workspace,
        name="open-loop-no-robot",
        scenario=None,
        robot=None,
        duration_s=1,
        command={"velocity_command": [0.2, 0.0, 0.0]},
    )
    assert _artifacts_by_role(outcome, "x-scenario-description") == []
    assert _artifacts_by_role(outcome, "review-instructions") == []
    verify_run(outcome.result_path.parent)
    assert_conforms(workspace["out"])


def test_named_scenario_run_keeps_catalog_description_without_direct_command_guide(workspace):
    outcome = _run(workspace)
    assert _artifacts_by_role(outcome, "review-instructions") == []
    (desc_entry,) = _artifacts_by_role(outcome, "x-scenario-description")
    assert desc_entry["sha256"] == _catalog_description_sha256()


def test_direct_command_no_simulator_writes_no_context_artifacts(workspace):
    outcome = _run(
        workspace,
        name="no-sim-cmd",
        scenario=None,
        sim="",
        command={"velocity_command": [0.2, 0.0, 0.0]},
    )
    assert _artifacts_by_role(outcome, "x-scenario-description") == []
    assert _artifacts_by_role(outcome, "review-instructions") == []


def test_direct_command_review_instructions_coexist_with_update_evaluators(workspace, tmp_path):
    from livingproof_verifier.update_evaluator import update_evaluators

    outcome = _run(
        workspace,
        name="with-later-review",
        scenario=None,
        duration_s=1,
        command={"velocity_command": [0.18, 0.0, 0.0]},
    )
    bundle_dir = tmp_path / "bundle"
    eval_dir = bundle_dir / "evaluators" / "reviewer"
    (eval_dir / "output").mkdir(parents=True)
    (eval_dir / "result.json").write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
    (eval_dir / "output" / "guide.md").write_text("# Reviewer guide\n", encoding="utf-8")
    bundle_path = bundle_dir / "bundle.json"
    bundle_path.write_text(
        json.dumps(
            [
                {
                    "evaluator": {
                        "id": "reviewer",
                        "title": "Reviewer",
                        "version": "1.0.0",
                        "verdict": "PASS",
                        "participation": "advisory",
                    },
                    "files": [
                        {
                            "path": "evaluators/reviewer/result.json",
                            "role": "evaluator-result",
                            "title": "Result",
                            "description": "Result JSON.",
                        },
                        {
                            "path": "evaluators/reviewer/output/guide.md",
                            "role": "review-instructions",
                            "title": "Reviewer instructions",
                            "description": "Additional instructions.",
                        },
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    updated = update_evaluators(outcome.result_path.parent, bundle_path, tmp_path / "updated")
    guide_paths = [
        item["path"]
        for item in updated.manifest["artifacts"]
        if item["role"] == "review-instructions"
    ]
    assert guide_paths == [
        "review-instructions/direct-command.md",
        "evaluators/reviewer/output/guide.md",
    ]
    verify_run(tmp_path / "updated")


def test_direct_command_stopped_trial_still_records_planned_context(workspace):
    # Patch spy simulator's run_with_robot to fail after setup.
    spy_path = workspace["plugin"] / "spy_sim.py"
    original = spy_path.read_text(encoding="utf-8")
    target = "    def run_with_robot(self, trial, robot):"
    assert target in original
    spy_path.write_text(
        original.replace(
            target,
            "    def run_with_robot(self, trial, robot):\n"
            "        raise RuntimeError('boom during trial')\n"
            "    def _unused(self, trial, robot):",
            1,
        ),
        encoding="utf-8",
    )
    sys.modules.pop("spy_sim", None)
    with pytest.raises(VerificationExecutionError) as exc_info:
        _run(
            workspace,
            name="stopped-direct-fail",
            scenario=None,
            duration_s=1,
            command={"velocity_command": [0.18, 0.0, 0.0]},
        )
    failed = exc_info.value.outcome
    assert failed is not None
    assert failed.result["verdict"] == "INCONCLUSIVE"
    assert _artifacts_by_role(failed, "stop-record")
    (desc_entry,) = _artifacts_by_role(failed, "x-scenario-description")
    desc_doc = json.loads((failed.result_path.parent / desc_entry["path"]).read_text("utf-8"))
    assert "Planned duration: 1 s." in desc_doc["mission"]["description"]
    (guide_entry,) = _artifacts_by_role(failed, "review-instructions")
    guide_text = (failed.result_path.parent / guide_entry["path"]).read_text("utf-8")
    assert "Planned duration: `1` s" in guide_text
    verify_run(failed.result_path.parent)


def test_direct_command_helpers_handle_absent_optional_fields_and_backticks():
    from livingproof_verifier.runner import (
        _direct_command_description,
        _direct_command_review_instructions,
        _md_code,
    )

    assert _md_code("drive-hallway") == "`drive-hallway`"
    assert _md_code("a`b") == "``a`b``"
    assert _md_code("`lead") == "`` `lead ``"
    assert _md_code("line1\nline2") == "`line1 line2`"

    desc = _direct_command_description(
        trial_name="a`b",
        command={"velocity_command": [0.18, -0.0, 0.0]},
        duration_s=None,
        world_name=None,
        robot_name=None,
        sim_name="spy",
        closed_loop_steps=None,
        control_dt_s=None,
    )
    assert "World:" not in desc["mission"]["description"]
    assert "Robot:" not in desc["mission"]["description"]
    guide = _direct_command_review_instructions(
        trial_name="a`b",
        command={"velocity_command": [0.18, -0.0, 0.0]},
        duration_s=None,
        world_name=None,
        robot_name=None,
        sim_name="spy",
        closed_loop_steps=None,
        control_dt_s=None,
    )
    assert "- Trial: ``a`b``" in guide
    assert "- World:" not in guide
    assert "- Robot:" not in guide
    assert "- Planned duration: not specified" in guide
