# SPDX-License-Identifier: Apache-2.0
"""The world boundary check ends a closed-loop trial (verifier#73).

Outcomes are asserted by verdict, recorded words, record keys and error types, not message text.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from livingproof_results import assert_conforms, verify_run
from livingproof_sim import EndTrial, SimulationObservation

from livingproof_verifier import boundaries as b
from livingproof_verifier import runner
from livingproof_verifier.records import (
    BOUNDARY_CHECK_SCHEMA,
    STOP_RECORD_SCHEMA,
    RecordSchemaError,
    check_record,
)
from livingproof_verifier.runner import VerificationExecutionError, run_verification
from livingproof_verifier.scenario import _exit_place

# hallway-open 0.2.0's region: 6 m by 1.5 m, centred on the origin.
BOUNDARIES = {
    "vertices": [[-3.0, -0.75], [3.0, -0.75], [3.0, 0.75], [-3.0, 0.75]],
    "edges": [
        {"name": "wall-right", "kind": "wall"},
        {"name": "exit", "kind": "floor-edge"},
        {"name": "wall-left", "kind": "wall"},
        {"name": "entrance", "kind": "floor-edge"},
    ],
}
BOUNDARY = b.plan_boundary({"spec": {"boundaries": BOUNDARIES}}, closed_loop=True, exit="exit")
REGION = BOUNDARY.boundary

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


# --- the geometry -----------------------------------------------------------------------------


def test_the_plan_for_each_kind_of_world():
    assert BOUNDARY.status == b.CHECKED and BOUNDARY.reason is None and BOUNDARY.exit == "exit"
    cases = [
        (None, True, (b.NOT_APPLICABLE, b.NO_WORLD)),
        ({"spec": {"boundaries": BOUNDARIES}}, False, (b.NOT_APPLICABLE, b.OPEN_LOOP)),
        ({"id": "hallway-open", "version": "0.2.0"}, True, (b.UNDECLARED, b.NO_WORLD_DOCUMENT)),
        ({"spec": {"id": "hallway-open"}}, True, (b.UNDECLARED, b.NO_BOUNDARIES)),
        (
            {"spec": {"boundaries": {"vertices": [], "edges": []}}},
            True,
            (b.UNDECLARED, b.INVALID_BOUNDARIES),
        ),
    ]
    for world, closed, expected in cases:
        plan = b.plan_boundary(world, closed_loop=closed, exit="exit")
        assert (plan.status, plan.reason) == expected, world
        assert plan.boundary is None


def test_an_exit_that_is_not_an_edge_is_no_exit():
    plan = b.plan_boundary({"spec": {"boundaries": BOUNDARIES}}, closed_loop=True, exit="nowhere")
    assert plan.exit is None


@pytest.mark.parametrize(
    ("p0", "p1", "edge"),
    [
        ((2.9, 0.0), (2.95, 0.1), None),
        ((2.99, 0.0), (3.01, 0.0), "exit"),
        ((2.99, 0.0), (3.0, 0.0), "exit"),
        ((-2.99, 0.0), (-3.01, 0.0), "entrance"),
        ((0.0, 0.74), (0.0, 0.76), "wall-left"),
        ((0.0, -0.7), (0.0, -0.8), "wall-right"),
        # A step ending on the vertex shared by wall-right (listed first) and the exit.
        ((2.9, -0.7), (3.0, -0.75), "exit"),
        ((2.9, 0.7), (3.0, 0.75), "exit"),
        # A long step through the exit, starting outside: the edge nearest the end.
        ((3.2, 0.0), (3.1, 0.0), "exit"),
    ],
)
def test_the_edge_crossed(p0, p1, edge):
    assert b.crossed_edge(REGION, p0, p1, "exit") == edge


def test_without_an_exit_a_shared_vertex_counts_for_the_edge_listed_first():
    assert b.crossed_edge(REGION, (2.9, -0.7), (3.0, -0.75), None) == "wall-right"


def test_the_end_word():
    assert b.end_word("exit", "exit") == b.MISSION_DONE == "mission-done"
    assert b.end_word("entrance", "exit") == b.LEFT_WORLD == "left-world"
    assert b.end_word("exit", None) == "left-world"


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"base_pose": {}},
        {"base_pose": {"position": [1.0]}},
        {"base_pose": {"position": [float("nan"), 0, 0]}},
        {"base_pose": {"position": [True, 0, 0]}},
    ],
)
def test_a_missing_or_bad_position_is_a_position_error(values):
    with pytest.raises(b.PositionError):
        b.base_position(values)


def test_the_scenario_exit_place():
    assert _exit_place({"places": {"start": "spawn-entrance", "exit": "exit"}}) == "exit"
    assert _exit_place({"places": {"start": "spawn-entrance"}}) is None
    assert _exit_place({}) is None


# --- the record schemas -----------------------------------------------------------------------

STOP = {
    "outcome": "execution-error",
    "planned_steps": 10,
    "control_calls": 3,
    "end": None,
    "error": "x",
}


@pytest.mark.parametrize(
    "record",
    [STOP, {**STOP, "end": {"reason": "left-world", "tick": 3, "detail": ""}}],
)
def test_the_stop_record_schema_accepts_an_execution_error(record):
    check_record(STOP_RECORD_SCHEMA, record)


@pytest.mark.parametrize(
    ("record", "path"),
    [
        ({**STOP, "stop": None}, ""),
        ({k: v for k, v in STOP.items() if k != "end"}, ""),
        ({**STOP, "outcome": "mission-failure"}, "outcome"),
        ({**STOP, "end": {"reason": "fall", "tick": 3, "detail": ""}}, "end"),
        ({**STOP, "end": {"reason": "left-world", "tick": 3, "detail": "", "edge": "exit"}}, "end"),
        ({**STOP, "error": ""}, "error"),
    ],
)
def test_the_stop_record_schema_refuses_unknown_keys_and_values(record, path):
    with pytest.raises(RecordSchemaError) as caught:
        check_record(STOP_RECORD_SCHEMA, record)
    assert (caught.value.schema, caught.value.path) == (STOP_RECORD_SCHEMA, path)


def test_the_boundary_check_schema():
    for record in (
        {"status": "checked", "reason": None},
        {"status": "undeclared", "reason": "no-boundaries"},
        {"status": "undeclared", "reason": "no-world-document"},
        {"status": "not-applicable", "reason": "no-world"},
        {"status": "not-applicable", "reason": "open-loop"},
    ):
        check_record(BOUNDARY_CHECK_SCHEMA, record)
    for record in (
        {"status": "checked", "reason": "no-world"},
        {"status": "not-applicable", "reason": None},
        {"status": "not-applicable", "reason": "no-world-document"},
        {"status": "undeclared", "reason": "no-world"},
        {"status": "checked", "reason": None, "edge": "exit"},
    ):
        with pytest.raises(RecordSchemaError):
            check_record(BOUNDARY_CHECK_SCHEMA, record)


# --- the closed loop --------------------------------------------------------------------------


class Walker:
    """A controlled simulator whose base walks a fixed step each period."""

    def __init__(self, step=(0.5, 0.0), *, pose=True, swallow=False, start=(0.0, 0.0)):
        self.step = step
        self.start = start
        self.pose = pose
        self.swallow = swallow
        self.robot_calls = 0

    def setup(self, config):
        self.config = config

    def run(self, trial):
        return [self._observe(0)]

    def _observe(self, tick):
        values = {"tick": tick}
        if self.pose:
            position = [
                self.start[0] + self.step[0] * tick,
                self.start[1] + self.step[1] * tick,
                0.7,
            ]
            values["base_pose"] = {"position": position, "quaternion": [1.0, 0.0, 0.0, 0.0]}
        return SimulationObservation(step=tick, time_s=round(tick * 0.02, 9), values=values)

    def run_with_robot(self, trial, robot):
        robot.model()
        observations = [self._observe(0)]
        for tick in range(1, trial["steps"] + 1):
            try:
                robot.control(dict(observations[-1].values), dict(trial["command"]))
            except EndTrial:
                if not self.swallow:
                    return observations
            observations.append(self._observe(tick))
        return observations

    def stop(self):
        pass


def _use(monkeypatch, sim, *, exit=None):
    _, info = runner._resolve_sim("mock")
    monkeypatch.setattr(runner, "_resolve_sim", lambda name: (sim, info))
    if exit is not None:
        # The scenario's places.exit: scenarios still pin unbounded worlds, so it is given here.
        plan = runner.plan_boundary
        monkeypatch.setattr(
            runner, "plan_boundary", lambda world, **kw: plan(world, **{**kw, "exit": exit})
        )


def _config(tmp_path, monkeypatch, world) -> Path:
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "boundary_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "boundary",
                "grading": "robot",
                "entrypoint": {"module": "boundary_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    trial = {"name": "bounded", "duration_s": 0.2}
    if world is not None:
        (tmp_path / "world.json").write_text(json.dumps(world), encoding="utf-8")
        trial["world"] = {"document": "world.json"}
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "format": "livingproof-verifier-config/2.0.0",
                "trial": trial,
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return path


BOUNDED = {
    "format": "livingproof-world/0.3",
    "id": "hallway-open",
    "content_version": "0.2.0",
    "boundaries": BOUNDARIES,
}
UNBOUNDED = {"format": "livingproof-world/0.1", "id": "hallway-open", "content_version": "0.1.0"}


def _recorded(out: Path):
    (run_json,) = out.glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(out)
    run = json.loads(run_json.read_text(encoding="utf-8"))
    roles = {a["role"]: run_json.parent / a["path"] for a in run["artifacts"]}
    manifest = json.loads(roles["evidence-manifest"].read_text(encoding="utf-8"))
    trial_file = roles["evidence-manifest"].parent / manifest["trial"]["path"]
    trial = json.loads(trial_file.read_text(encoding="utf-8"))
    check = json.loads(roles["x-boundary-check"].read_text(encoding="utf-8"))
    stop = (
        json.loads(roles["stop-record"].read_text(encoding="utf-8"))
        if "stop-record" in roles
        else None
    )
    return run, manifest["trial"], trial, check, stop


@pytest.mark.parametrize(
    ("step", "exit", "word", "tick"),
    [
        # x = 0.5 (tick - 1) reaches the exit edge x = 3 on tick 7.
        ((0.5, 0.0), "exit", "mission-done", 7),
        ((0.5, 0.0), None, "left-world", 7),
        # y = 0.2 (tick - 1) crosses wall-left y = 0.75 on tick 5.
        ((0.0, 0.2), "exit", "left-world", 5),
        ((-0.5, 0.0), "exit", "left-world", 7),
    ],
)
def test_a_crossing_ends_the_trial_with_its_end_word(tmp_path, monkeypatch, step, exit, word, tick):
    sim = Walker(step)
    _use(monkeypatch, sim, exit=exit)
    outcome = run_verification(
        _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
    )
    run, recorded, trial, check, stop = _recorded(tmp_path / "out")
    assert outcome.verdict == run["verdict"] == "PASS"
    assert recorded["outcome"] == "PASS"
    assert trial["end"] == word
    assert [o["step"] for o in trial["observations"]] == list(range(tick))
    assert set(trial) == {"end", "observations"}
    assert check == {"status": "checked", "reason": None}
    assert stop is None


def test_a_trial_that_never_crosses_runs_its_full_duration(tmp_path, monkeypatch):
    _use(monkeypatch, Walker((0.01, 0.0)), exit="exit")
    outcome = run_verification(
        _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
    )
    _, _, trial, check, _ = _recorded(tmp_path / "out")
    assert outcome.verdict == "PASS"
    assert trial["end"] == "time_limit"
    assert len(trial["observations"]) == 11
    assert check["status"] == "checked"


@pytest.mark.parametrize(
    ("step", "word"),
    [
        # Observation 10, after the last of the 10 control calls, is x = 3.0: on the exit edge.
        ((0.3, 0.0), "mission-done"),
        # Observation 10 is y = 0.8, past wall-left y = 0.75; observation 9 (y = 0.72) is inside.
        ((0.0, 0.08), "left-world"),
    ],
)
def test_a_crossing_in_the_final_observation_ends_the_trial(tmp_path, monkeypatch, step, word):
    _use(monkeypatch, Walker(step), exit="exit")
    outcome = run_verification(
        _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
    )
    run, recorded, trial, check, stop = _recorded(tmp_path / "out")
    assert outcome.verdict == run["verdict"] == "PASS"
    assert recorded["outcome"] == "PASS"
    assert trial["end"] == word
    assert [o["step"] for o in trial["observations"]] == list(range(11))
    assert check == {"status": "checked", "reason": None}
    assert stop is None


class FinalWithoutPose(Walker):
    """A walker whose last observation, after the 10th control call, has no base pose."""

    def _observe(self, tick):
        observation = super()._observe(tick)
        if tick == 10:
            del observation.values["base_pose"]
        return observation


def test_a_final_observation_without_a_position_is_an_execution_error(tmp_path, monkeypatch):
    _use(monkeypatch, FinalWithoutPose((0.01, 0.0)), exit="exit")
    with pytest.raises(VerificationExecutionError) as caught:
        run_verification(
            _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
        )
    assert isinstance(caught.value.__cause__.__cause__, b.PositionError)
    run, recorded, _, _, stop = _recorded(tmp_path / "out")
    assert run["verdict"] == "INCONCLUSIVE"
    assert recorded["outcome"] == "ERROR"
    assert (stop["outcome"], stop["control_calls"], stop["end"]) == ("execution-error", 10, None)


def test_an_unbounded_world_is_inconclusive(tmp_path, monkeypatch):
    _use(monkeypatch, Walker((0.5, 0.0)), exit="exit")
    outcome = run_verification(
        _config(tmp_path, monkeypatch, UNBOUNDED), tmp_path / "out", robot="mock", sim="mock"
    )
    run, recorded, trial, check, stop = _recorded(tmp_path / "out")
    assert outcome.verdict == run["verdict"] == "INCONCLUSIVE"
    assert run["evaluators"][0]["verdict"] == "PASS"
    assert recorded["outcome"] == "PASS"
    assert trial["end"] == "time_limit"
    assert check == {"status": "undeclared", "reason": "no-boundaries"}
    assert stop is None


def test_a_bounded_world_given_only_by_id_and_version_is_checked(tmp_path, monkeypatch):
    from livingproof_worlds import world_sha256

    _use(monkeypatch, Walker((0.5, 0.0)), exit="exit")
    config = _config(tmp_path, monkeypatch, None)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["trial"]["world"] = {"id": "hallway-open", "version": "0.2.0"}
    config.write_text(json.dumps(document), encoding="utf-8")
    outcome = run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    run, recorded, trial, check, stop = _recorded(tmp_path / "out")
    assert outcome.verdict == run["verdict"] == "PASS"
    assert run["evaluators"][0]["verdict"] == "PASS"
    assert recorded["outcome"] == "PASS"
    assert trial["end"] == "mission-done"
    assert check == {"status": "checked", "reason": None}
    assert stop is None
    assert run["world"]["sha256"] == world_sha256("hallway-open", "0.2.0")


def test_an_unbounded_world_given_only_by_id_and_version_is_inconclusive(tmp_path, monkeypatch):
    from livingproof_worlds import world_sha256

    _use(monkeypatch, Walker((0.5, 0.0)), exit="exit")
    config = _config(tmp_path, monkeypatch, None)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["trial"]["world"] = {"id": "hallway-open", "version": "0.1.0"}
    config.write_text(json.dumps(document), encoding="utf-8")
    outcome = run_verification(config, tmp_path / "out", robot="mock", sim="mock")
    run, recorded, trial, check, stop = _recorded(tmp_path / "out")
    assert outcome.verdict == run["verdict"] == "INCONCLUSIVE"
    assert run["evaluators"][0]["verdict"] == "PASS"
    assert recorded["outcome"] == "PASS"
    assert trial["end"] == "time_limit"
    assert check == {"status": "undeclared", "reason": "no-boundaries"}
    assert stop is None
    assert run["world"]["sha256"] == world_sha256("hallway-open", "0.1.0")


def test_no_world_is_recorded_as_not_applicable(tmp_path, monkeypatch):
    _use(monkeypatch, Walker((0.5, 0.0)), exit="exit")
    outcome = run_verification(
        _config(tmp_path, monkeypatch, None), tmp_path / "out", robot="mock", sim="mock"
    )
    _, _, trial, check, _ = _recorded(tmp_path / "out")
    assert outcome.verdict == "PASS"
    assert trial["end"] == "time_limit"
    assert check == {"status": "not-applicable", "reason": "no-world"}


def test_an_open_loop_trial_is_recorded_as_not_applicable(tmp_path, monkeypatch):
    _use(monkeypatch, Walker((0.5, 0.0)))
    config = _config(tmp_path, monkeypatch, BOUNDED)
    outcome = run_verification(config, tmp_path / "out", sim="mock")
    (run_json,) = (tmp_path / "out").glob("runs/*/run.json")
    run = json.loads(run_json.read_text(encoding="utf-8"))
    (check,) = [a for a in run["artifacts"] if a["role"] == "x-boundary-check"]
    assert outcome.verdict == "PASS"
    assert json.loads((run_json.parent / check["path"]).read_text(encoding="utf-8")) == {
        "status": "not-applicable",
        "reason": "open-loop",
    }


def test_a_bounded_trial_without_a_position_is_an_execution_error(tmp_path, monkeypatch):
    _use(monkeypatch, Walker(pose=False), exit="exit")
    with pytest.raises(VerificationExecutionError):
        run_verification(
            _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
        )
    run, recorded, _, check, stop = _recorded(tmp_path / "out")
    assert run["verdict"] == "INCONCLUSIVE"
    assert recorded["outcome"] == "ERROR"
    assert check["status"] == "checked"
    assert (stop["outcome"], stop["control_calls"], stop["end"]) == ("execution-error", 1, None)


@pytest.mark.parametrize(
    ("start", "exit"),
    [
        # On the exit edge, beyond it, and on the vertex the exit shares with wall-left.
        ((3.0, 0.0), "exit"),
        ((5.0, 0.0), "exit"),
        ((3.0, 0.75), "exit"),
        # On or past a non-exit edge: wall-left, wall-right and the entrance.
        ((0.0, 0.75), "exit"),
        ((0.0, 2.0), "exit"),
        ((0.0, -0.75), "exit"),
        ((-3.0, 0.0), "exit"),
        ((-5.0, 0.0), "exit"),
        # Past the exit edge when the scenario names no exit (it would be left-world).
        ((5.0, 0.0), None),
    ],
)
def test_a_trial_that_starts_on_or_past_any_edge_is_an_execution_error(
    tmp_path, monkeypatch, start, exit
):
    _use(monkeypatch, Walker((0.0, 0.0), start=start), exit=exit)
    with pytest.raises(VerificationExecutionError) as caught:
        run_verification(
            _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
        )
    assert isinstance(caught.value.__cause__.__cause__, b.StartError)
    run, recorded, _, check, stop = _recorded(tmp_path / "out")
    assert run["verdict"] == "INCONCLUSIVE"
    assert recorded["outcome"] == "ERROR"
    assert check == {"status": "checked", "reason": None}
    assert (stop["outcome"], stop["control_calls"], stop["end"]) == ("execution-error", 1, None)


def test_a_simulator_that_swallows_the_end_is_an_execution_error(tmp_path, monkeypatch):
    _use(monkeypatch, Walker((0.5, 0.0), swallow=True), exit="exit")
    with pytest.raises(VerificationExecutionError):
        run_verification(
            _config(tmp_path, monkeypatch, BOUNDED), tmp_path / "out", robot="mock", sim="mock"
        )
    run, recorded, _, _, stop = _recorded(tmp_path / "out")
    assert run["verdict"] == "INCONCLUSIVE"
    assert recorded["outcome"] == "ERROR"
    assert stop["end"] == {"reason": "mission-done", "tick": 7, "detail": ""}
    assert stop["control_calls"] == 10


def test_the_records_are_checked_where_they_are_written(tmp_path):
    from livingproof_sim import RunOutcome, RunResult

    bad_stop = RunResult(RunOutcome.EXECUTION_ERROR, 1, 1, None, "")
    with pytest.raises(VerificationExecutionError) as caught:
        runner._record_stop(None, tmp_path, bad_stop)
    assert isinstance(caught.value.__cause__, RecordSchemaError)
    assert caught.value.__cause__.schema == STOP_RECORD_SCHEMA
    with pytest.raises(VerificationExecutionError) as caught:
        runner._record_boundary_check(None, tmp_path, b.BoundaryPlan(b.CHECKED, b.NO_WORLD))
    assert caught.value.__cause__.schema == BOUNDARY_CHECK_SCHEMA
    assert list(tmp_path.iterdir()) == []
