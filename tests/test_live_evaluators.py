# SPDX-License-Identifier: Apache-2.0
"""Functional tests for asynchronous live evaluators, early end, and live-vs-replay checks (#138)."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier import runner as verifier_runner
from livingproof_verifier.live import LIVE_PROTOCOL, LIVE_RECORD_FILE, ROLE_LIVE_RECORD
from livingproof_verifier.records import (
    LIVE_RECORD_SCHEMA,
    STOP_RECORD_SCHEMA,
    RecordSchemaError,
    check_record,
)
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    VerificationExecutionError,
    run_verification,
)

WORLD_DOC = {
    "id": "hallway-live",
    "content_version": "1.0.0",
    "boundaries": {
        "vertices": [[-3.0, -1.0], [10.0, -1.0], [10.0, 1.0], [-3.0, 1.0]],
        "edges": [
            {"name": "wall-right", "kind": "wall"},
            {"name": "exit", "kind": "floor-edge"},
            {"name": "wall-left", "kind": "wall"},
            {"name": "entrance", "kind": "floor-edge"},
        ],
    },
}
WALK = {"velocity_command": [0.5, 0.0, 0.0]}

LIVE_ROBOT_SRC = textwrap.dedent(
    r"""
    import os
    import time

    from livingproof_robot import RobotCapability, RobotModel, RobotObservation

    TICK_TIMESTAMPS = []


    class LiveRobot:
        def capabilities(self):
            return [RobotCapability(name="live-bot", version="1.0")]

        def apply(self, inputs):
            raise AssertionError("apply() must not be called")

        def observe(self):
            return RobotObservation(time_s=0.0, values={"standing": True})

        def model(self):
            return RobotModel(
                format="mjcf",
                path="models/live.xml",
                sha256="a" * 64,
                base_body="pelvis",
                keyframe=None,
                actuators=("hip",),
                sensors=("imu",),
                control_dt_s=0.02,
            )

        def control(self, sensors, command):
            t0 = time.monotonic()
            delay_ms = float(os.environ.get("LIVE_ROBOT_SLEEP_MS", "0"))
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            TICK_TIMESTAMPS.append(t0)
            return {"hip": 0.1}


    def build():
        return LiveRobot()
    """
)

LIVE_SIM_SRC = textwrap.dedent(
    r"""
    import os

    from livingproof_sim import EndTrial, SimInfo, SimulationObservation


    class LiveSim:
        def info(self):
            return SimInfo(name="livesim", version="1.0.0", distribution="livesim", entry_point="live_sim_mod:build")

        def setup(self, config):
            self._config = config

        def run(self, trial):
            return [SimulationObservation(step=0, time_s=0.0, values={"base_height": 0.8})]

        def run_with_robot(self, trial, robot):
            robot.model()
            fall_tick = int(os.environ.get("LIVE_SIM_FALL_TICK", "0"))
            exit_tick = int(os.environ.get("LIVE_SIM_EXIT_TICK", "0"))
            steps = trial["steps"]

            def _values_for(step_idx: int) -> dict:
                # 1-based control tick receiving step_idx is step_idx + 1.
                tick = step_idx + 1
                x = 1.0 + step_idx * 0.2
                if exit_tick and tick >= exit_tick:
                    x = 25.0  # past hallway-open exit edge
                height = 0.2 if (fall_tick and tick >= fall_tick) else 0.85
                return {
                    "base_pose": {"position": [x, 0.0, height]},
                    "base_height": height,
                }

            def _maybe_write_video() -> None:
                media_dir = self._config.get("media_dir") if isinstance(self._config, dict) else None
                if media_dir:
                    from pathlib import Path

                    Path(media_dir).mkdir(parents=True, exist_ok=True)
                    (Path(media_dir) / f"{trial['name']}.webm").write_bytes(
                        b"\x1a\x45\xdf\xa3fake-webm-video"
                    )

            observations = [SimulationObservation(step=0, time_s=0.0, values=_values_for(0))]
            for tick in range(1, steps + 1):
                try:
                    robot.control(dict(observations[-1].values), dict(trial["command"]))
                except EndTrial:
                    _maybe_write_video()
                    return observations
                observations.append(
                    SimulationObservation(
                        step=tick,
                        time_s=round(tick * 0.02, 9),
                        values=_values_for(tick),
                    )
                )
            _maybe_write_video()
            return observations

        def stop(self):
            return None


    def build():
        return LiveSim()
    """
)

# Configurable live + replay evaluator module.
# Modes via env vars:
#   LIVE_EVAL_MODE:
#     - "fall": settles FAIL when base_height < 0.5 (both live and replay agree)
#     - "pass-settle": settles PASS on tick 2 (both live and replay agree; must NOT end trial)
#     - "disagree-live-fail": live settles FAIL on tick 2, replay returns PASS
#     - "disagree-replay-fail": live stays open & returns PASS, replay returns FAIL
#     - "disagree-settled-tick": live settles FAIL on tick 2, replay returns FAIL with settled_tick=4
#     - "slow-fail": sleeps LIVE_EVAL_SLEEP_MS on tick 2 then settles FAIL on tick 2 (replay agrees)
#     - "incomplete-open": only reports status for ticks <= 3, stays open & writes PASS
#     - "hang-on-end": ignores end and sleeps 10s
#     - "bad-json": prints malformed JSON to stdout
#     - "unsettle": settles FAIL on tick 2 then sends status open on tick 3
#     - "crash-live": exits with code 2 in live mode
LIVE_EVAL_SRC = textwrap.dedent(
    r"""
    import argparse
    import json
    import os
    import sys
    import time
    from pathlib import Path


    def _write_result(out: Path, verdict: str, *, settled_tick: int | None = None) -> None:
        out.parent.mkdir(parents=True, exist_ok=True)
        payload: dict = {
            "format": "livingproof-evaluator-result/2.0.0",
            "evaluator": {"version": "1.0.0", "display_name": "Fixture Live Evaluator"},
            "verdict": verdict,
        }
        if settled_tick is not None:
            payload["settled_tick"] = settled_tick
        out.write_text(json.dumps(payload, indent=2), encoding="utf-8")


    def _run_live(out: Path, mode: str) -> int:
        if mode == "crash-live":
            sys.stderr.write("live crash\n")
            return 2
        settled_tick = None
        settled_verdict = None
        sleep_ms = float(os.environ.get("LIVE_EVAL_SLEEP_MS", "0"))

        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            mtype = msg["type"]
            if mtype == "begin":
                continue
            if mtype == "step":
                tick = msg["tick"]
                values = msg["values"]
                if mode == "bad-json":
                    sys.stdout.write("{not-valid-json\n")
                    sys.stdout.flush()
                    continue
                if mode == "slow-fail" and tick == 2 and sleep_ms > 0:
                    time.sleep(sleep_ms / 1000.0)
                if mode in ("fall", "slow-fail") and settled_verdict is None:
                    if values.get("base_height", 1.0) < 0.5:
                        settled_tick = tick
                        settled_verdict = "FAIL"
                        sys.stdout.write(
                            json.dumps(
                                {
                                    "type": "settled",
                                    "tick": tick,
                                    "verdict": "FAIL",
                                    "check": "min-base-height",
                                    "detail": f"fell at tick {tick}",
                                }
                            )
                            + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        sys.stdout.write(
                            json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                        )
                        sys.stdout.flush()
                elif mode == "pass-settle" and settled_verdict is None:
                    if tick == 2:
                        settled_tick = tick
                        settled_verdict = "PASS"
                        sys.stdout.write(
                            json.dumps(
                                {
                                    "type": "settled",
                                    "tick": tick,
                                    "verdict": "PASS",
                                    "check": "early-pass",
                                    "detail": "passed early",
                                }
                            )
                            + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        sys.stdout.write(
                            json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                        )
                        sys.stdout.flush()
                elif mode in ("disagree-live-fail", "disagree-settled-tick") and settled_verdict is None:
                    if tick == 2:
                        settled_tick = tick
                        settled_verdict = "FAIL"
                        sys.stdout.write(
                            json.dumps(
                                {
                                    "type": "settled",
                                    "tick": tick,
                                    "verdict": "FAIL",
                                    "check": "nondeterministic",
                                    "detail": "live failed",
                                }
                            )
                            + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        sys.stdout.write(
                            json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                        )
                        sys.stdout.flush()
                elif mode == "unsettle":
                    if tick == 2:
                        settled_tick = tick
                        settled_verdict = "FAIL"
                        sys.stdout.write(
                            json.dumps(
                                {
                                    "type": "settled",
                                    "tick": tick,
                                    "verdict": "FAIL",
                                    "check": "bad",
                                    "detail": "settled",
                                }
                            )
                            + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        sys.stdout.write(
                            json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                        )
                        sys.stdout.flush()
                elif mode == "incomplete-open":
                    if tick <= 3:
                        sys.stdout.write(
                            json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                        )
                        sys.stdout.flush()
                elif mode == "disagree-replay-fail":
                    sys.stdout.write(
                        json.dumps({"type": "status", "tick": tick, "state": "open"}) + "\n"
                    )
                    sys.stdout.flush()
            elif mtype == "end":
                if mode == "hang-on-end":
                    time.sleep(10.0)
                verdict = settled_verdict or "PASS"
                _write_result(out, verdict, settled_tick=settled_tick)
                return 0
        verdict = settled_verdict or "PASS"
        _write_result(out, verdict, settled_tick=settled_tick)
        return 0


    def _run_replay(manifest_path: Path, out: Path, mode: str) -> int:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        trial_rel = manifest["trial"]["path"]
        trial_doc = json.loads((manifest_path.parent / trial_rel).read_text(encoding="utf-8"))
        observations = trial_doc["observations"] if isinstance(trial_doc, dict) else trial_doc

        if mode == "disagree-live-fail":
            _write_result(out, "PASS")
            return 0
        if mode == "disagree-replay-fail":
            _write_result(out, "FAIL")
            return 0
        if mode == "disagree-settled-tick":
            _write_result(out, "FAIL", settled_tick=4)
            return 0
        if mode in ("pass-settle", "incomplete-open"):
            _write_result(out, "PASS")
            return 0
        for idx, obs in enumerate(observations, start=1):
            if obs["values"].get("base_height", 1.0) < 0.5:
                _write_result(out, "FAIL", settled_tick=idx)
                return 0
        _write_result(out, "PASS")
        return 0


    def main() -> int:
        parser = argparse.ArgumentParser()
        parser.add_argument("manifest", nargs="?", type=Path)
        parser.add_argument("--live", action="store_true")
        parser.add_argument("--out", required=True, type=Path)
        args = parser.parse_args()
        mode = os.environ.get("LIVE_EVAL_MODE", "fall")
        if args.live:
            return _run_live(args.out, mode)
        assert args.manifest is not None
        return _run_replay(args.manifest, args.out, mode)


    if __name__ == "__main__":
        raise SystemExit(main())
    """
)

SECONDARY_FAIL_EVAL_SRC = textwrap.dedent(
    r"""
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(
            {
                "format": "livingproof-evaluator-result/2.0.0",
                "evaluator": {"version": "1.0.0", "display_name": "Trustworthy Secondary"},
                "verdict": "FAIL",
            }
        ),
        encoding="utf-8",
    )
    """
)


@pytest.fixture
def live_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    mod_dir = tmp_path / "mods"
    mod_dir.mkdir()
    (mod_dir / "live_robot_mod.py").write_text(LIVE_ROBOT_SRC, encoding="utf-8")
    (mod_dir / "live_sim_mod.py").write_text(LIVE_SIM_SRC, encoding="utf-8")
    (mod_dir / "live_eval_mod.py").write_text(LIVE_EVAL_SRC, encoding="utf-8")
    (mod_dir / "secondary_fail_eval_mod.py").write_text(SECONDARY_FAIL_EVAL_SRC, encoding="utf-8")

    monkeypatch.syspath_prepend(str(mod_dir))
    monkeypatch.setenv("PYTHONPATH", str(mod_dir))

    import live_robot_mod
    import live_sim_mod

    live_robot_mod.TICK_TIMESTAMPS.clear()

    def _fake_resolve_robot(name: str):
        if name == "livebot":
            return live_robot_mod.build()
        raise AssertionError(f"unexpected robot {name}")

    def _fake_resolve_sim(name: str):
        if name == "livesim":
            sim = live_sim_mod.build()
            return sim, sim.info()
        raise AssertionError(f"unexpected sim {name}")

    monkeypatch.setattr(verifier_runner, "_resolve_robot", _fake_resolve_robot)
    monkeypatch.setattr(verifier_runner, "_resolve_sim", _fake_resolve_sim)

    return {
        "tmp_path": tmp_path,
        "out": tmp_path / "results",
        "robot_mod": live_robot_mod,
    }


def _write_world(tmp_path: Path) -> Path:
    world_path = tmp_path / "world.json"
    world_path.write_text(json.dumps(WORLD_DOC, indent=2), encoding="utf-8")
    return world_path


def _write_config(
    tmp_path: Path,
    *,
    duration_s: float = 0.4,
    end_on_settled: Any = True,
    can_end_trial: bool = True,
    grading: str = "robot",
    extra_evaluators: list[dict[str, Any]] | None = None,
    live_override: Any = None,
) -> Path:
    live_section: Any = (
        live_override
        if live_override is not None
        else {
            "protocol": LIVE_PROTOCOL,
            "arguments": ["--live", "--out", "{result}"],
            "can_end_trial": can_end_trial,
        }
    )
    evaluators: list[dict[str, Any]] = [
        {
            "id": "scenario",
            "grading": grading,
            "entrypoint": {"module": "live_eval_mod"},
            "arguments": ["{evidence_manifest}", "--out", "{result}"],
            "exit_codes": {"0": "result"},
            "live": live_section,
        }
    ]
    if extra_evaluators:
        evaluators.extend(extra_evaluators)
    trial: dict[str, Any] = {
        "name": "live-trial",
        "world": {"document": str(_write_world(tmp_path))},
        "duration_s": duration_s,
        "command": WALK,
    }
    if end_on_settled is not None:
        trial["end_on_settled"] = end_on_settled
    cfg = {
        "format": CONFIG_FORMAT,
        "trial": trial,
        "evaluators": evaluators,
    }
    cfg_path = tmp_path / "verifier.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg_path


def _load_trial_doc(run_dir: Path) -> dict[str, Any]:
    manifest = json.loads((run_dir / "evidence-manifest" / "manifest.json").read_text("utf-8"))
    rel = manifest["trial"]["path"]
    return json.loads((run_dir / "evidence-manifest" / rel).read_text("utf-8"))


# ---------------------------------------------------------------------------
# Case 1 (Keel): trusted settled FAIL stops the trial cleanly and grades FAIL
# ---------------------------------------------------------------------------


def test_case1_trusted_settled_fail_stops_trial_early_and_grades_fail(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "fall")
    monkeypatch.setenv("LIVE_SIM_FALL_TICK", "3")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "8")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.4)  # 20 planned steps
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "FAIL"
    run_dir = outcome.result_path.parent
    assert_conforms(run_dir)
    verify_run(run_dir)

    trial_doc = _load_trial_doc(run_dir)
    assert trial_doc["end"] == "verdict-settled"
    assert len(trial_doc["observations"]) < 20

    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    check_record(LIVE_RECORD_SCHEMA, live_record)
    assert live_record["protocol"] == LIVE_PROTOCOL
    assert live_record["end_on_settled"] is True
    assert live_record["delivered_ticks"] == len(trial_doc["observations"])
    assert live_record["stop_event"] is not None
    assert live_record["stop_event"]["reason"] == "verdict-settled"
    assert live_record["stop_event"]["evaluator_id"] == "scenario"
    assert live_record["stop_event"]["check"] == "min-base-height"
    assert live_record["stop_event"]["trigger_tick"] == 3
    assert live_record["stop_event"]["effective_tick"] > 3

    ev = live_record["evaluators"][0]
    assert ev["agreement"] is True
    assert ev["integrity_error"] is None
    assert ev["live_verdict"] == "FAIL"
    assert ev["replay_verdict"] == "FAIL"
    assert ev["trigger_tick"] == 3
    assert ev["effective_tick"] == live_record["stop_event"]["effective_tick"]

    # run.json records live.json under named role live-record (livingproof-results>=4.10.0)
    import livingproof_results

    assert ROLE_LIVE_RECORD == livingproof_results.ROLE_LIVE_RECORD == "live-record"
    roles = {a["path"]: a["role"] for a in outcome.result["artifacts"]}
    assert roles[LIVE_RECORD_FILE] == "live-record"


def test_end_on_settled_false_records_full_duration(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "fall")
    monkeypatch.setenv("LIVE_SIM_FALL_TICK", "3")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "5")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.2, end_on_settled=False)  # 10 steps
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "FAIL"
    run_dir = outcome.result_path.parent
    trial_doc = _load_trial_doc(run_dir)
    assert trial_doc["end"] == "time_limit"
    assert len(trial_doc["observations"]) == 11  # 10 control steps + final observation

    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    assert live_record["end_on_settled"] is False
    assert live_record["stop_event"] is None
    assert live_record["evaluators"][0]["trigger_tick"] == 3
    assert live_record["evaluators"][0]["effective_tick"] is None
    assert live_record["evaluators"][0]["agreement"] is True


def test_settled_pass_never_ends_trial_early(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "pass-settle")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "5")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.2)  # 10 steps
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "PASS"
    run_dir = outcome.result_path.parent
    trial_doc = _load_trial_doc(run_dir)
    assert trial_doc["end"] == "time_limit"
    assert len(trial_doc["observations"]) == 11

    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    assert live_record["stop_event"] is None
    assert live_record["evaluators"][0]["settled"]["verdict"] == "PASS"
    assert live_record["evaluators"][0]["effective_tick"] is None
    assert live_record["evaluators"][0]["agreement"] is True


# ---------------------------------------------------------------------------
# Case 2 (Keel): live/replay disagreement -> INCONCLUSIVE, both outputs kept,
# provisional FAIL excluded from fold, separate trustworthy FAIL still FAIL
# ---------------------------------------------------------------------------


def test_case2_disagreement_live_fail_replay_pass_is_inconclusive_and_keeps_both_outputs(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "disagree-live-fail")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "8")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.4)
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    # Neither provisional verdict (live FAIL or replay PASS) grades the robot.
    assert outcome.verdict == "INCONCLUSIVE"
    assert outcome.result["evaluators"][0]["verdict"] == "INCONCLUSIVE"

    run_dir = outcome.result_path.parent
    assert_conforms(run_dir)
    verify_run(run_dir)

    # Both raw outputs are kept in the run folder.
    artifact_paths = {a["path"] for a in outcome.result["artifacts"]}
    assert "evaluators/scenario/live-result.json" in artifact_paths
    live_raw = json.loads((run_dir / "evaluators/scenario/live-result.json").read_text("utf-8"))
    assert live_raw["verdict"] == "FAIL"

    # Stop event and integrity error are recorded in live.json.
    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    assert live_record["stop_event"] is not None
    assert live_record["stop_event"]["reason"] == "verdict-settled"
    ev = live_record["evaluators"][0]
    assert ev["agreement"] is False
    assert ev["integrity_error"]["reason"] == "evaluator-nondeterminism"
    assert ev["live_verdict"] == "FAIL"
    assert ev["replay_verdict"] == "PASS"


def test_case2_disagreement_live_pass_replay_fail_is_inconclusive(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "disagree-replay-fail")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.1)
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "INCONCLUSIVE"
    live_record = json.loads((outcome.result_path.parent / LIVE_RECORD_FILE).read_text("utf-8"))
    ev = live_record["evaluators"][0]
    assert ev["agreement"] is False
    assert ev["integrity_error"]["reason"] == "evaluator-nondeterminism"


def test_case2_disagreement_settled_tick_mismatch_is_inconclusive(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "disagree-settled-tick")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "8")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.4)
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "INCONCLUSIVE"
    live_record = json.loads((outcome.result_path.parent / LIVE_RECORD_FILE).read_text("utf-8"))
    ev = live_record["evaluators"][0]
    assert ev["agreement"] is False
    assert ev["integrity_error"]["reason"] == "evaluator-nondeterminism"


def test_case2_separate_trustworthy_fail_still_grades_fail_alongside_disagreement(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "disagree-live-fail")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "8")

    secondary = {
        "id": "trustworthy-check",
        "grading": "none",
        "entrypoint": {"module": "secondary_fail_eval_mod"},
        "arguments": ["{evidence_manifest}", "--out", "{result}"],
        "exit_codes": {"0": "result"},
    }
    cfg = _write_config(live_env["tmp_path"], duration_s=0.4, extra_evaluators=[secondary])
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    # Disagreed evaluator contributes INCONCLUSIVE, trustworthy evaluator contributes FAIL -> FAIL.
    verdicts_by_id = {e["id"]: e["verdict"] for e in outcome.result["evaluators"]}
    assert verdicts_by_id["scenario"] == "INCONCLUSIVE"
    assert verdicts_by_id["trustworthy-check"] == "FAIL"
    assert outcome.verdict == "FAIL"


# ---------------------------------------------------------------------------
# Case 3 (Keel): slow monitor never blocks control ticks; trigger_tick vs
# effective_tick recorded separately; missing observations are never a PASS
# ---------------------------------------------------------------------------


def test_case3_slow_monitor_never_blocks_control_ticks_and_records_separate_ticks(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "slow-fail")
    monkeypatch.setenv("LIVE_SIM_FALL_TICK", "2")
    monkeypatch.setenv("LIVE_EVAL_SLEEP_MS", "120")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "15")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.6)  # 30 steps (~450ms robot time)
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    assert outcome.verdict == "FAIL"
    timestamps = live_env["robot_mod"].TICK_TIMESTAMPS
    assert len(timestamps) >= 4
    # No control tick waited for the 120ms slow monitor: inter-tick gaps stay well under 100ms.
    gaps = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    assert max(gaps) < 0.10, f"control tick appeared to wait for slow monitor: gaps={gaps}"

    live_record = json.loads((outcome.result_path.parent / LIVE_RECORD_FILE).read_text("utf-8"))
    check_record(LIVE_RECORD_SCHEMA, live_record)
    ev = live_record["evaluators"][0]
    assert ev["trigger_tick"] == 2
    assert ev["effective_tick"] is not None
    assert ev["effective_tick"] > ev["trigger_tick"]
    assert ev["highest_processed_tick"] >= ev["trigger_tick"]
    assert any(m["type"] == "status" and m["tick"] == 1 for m in ev["messages"])
    assert any(m["type"] == "settled" and m["tick"] == 2 for m in ev["messages"])


def test_case3_missing_observations_while_open_are_never_pass(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "incomplete-open")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.2)  # 10 steps -> 11 observations
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    # Evaluator reported only ticks 1..3 out of 11 delivered ticks -> never a PASS.
    assert outcome.verdict == "INCONCLUSIVE"
    live_record = json.loads((outcome.result_path.parent / LIVE_RECORD_FILE).read_text("utf-8"))
    ev = live_record["evaluators"][0]
    assert ev["highest_processed_tick"] == 3
    assert ev["delivered_ticks"] == 11
    assert ev["agreement"] is False
    assert ev["integrity_error"]["reason"] == "evaluator-nondeterminism"


# ---------------------------------------------------------------------------
# Precedence, validation, schema, and execution-error tests
# ---------------------------------------------------------------------------


def test_boundary_crossing_wins_over_verdict_settled_on_same_tick(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "fall")
    monkeypatch.setenv("LIVE_SIM_FALL_TICK", "2")
    monkeypatch.setenv("LIVE_SIM_EXIT_TICK", "2")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.2)
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)

    run_dir = outcome.result_path.parent
    trial_doc = _load_trial_doc(run_dir)
    assert trial_doc["end"] == "left-world"
    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    assert live_record["stop_event"] is None


def test_live_evaluator_timeout_on_end_is_execution_error(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", "hang-on-end")

    cfg = _write_config(live_env["tmp_path"], duration_s=0.06)
    with pytest.raises(VerificationExecutionError):
        run_verification(
            cfg,
            live_env["out"],
            robot="livebot",
            sim="livesim",
            media=False,
            live_finish_timeout_s=0.25,
        )


@pytest.mark.parametrize("mode", ["bad-json", "unsettle", "crash-live"])
def test_live_evaluator_protocol_or_exit_failure_is_execution_error(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("LIVE_EVAL_MODE", mode)

    cfg = _write_config(live_env["tmp_path"], duration_s=0.08)
    with pytest.raises(VerificationExecutionError):
        run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=False)


@pytest.mark.parametrize(
    "live_override,grading",
    [
        ("not-an-object", "robot"),
        ({"protocol": "wrong/1", "arguments": ["--live"]}, "robot"),
        ({"protocol": LIVE_PROTOCOL, "arguments": "--live"}, "robot"),
        ({"protocol": LIVE_PROTOCOL, "arguments": [], "can_end_trial": "yes"}, "robot"),
        ({"protocol": LIVE_PROTOCOL, "arguments": [], "can_end_trial": True}, "none"),
    ],
)
def test_invalid_live_descriptor_is_refused(
    tmp_path: Path, live_override: Any, grading: str
) -> None:
    cfg = _write_config(tmp_path, live_override=live_override, grading=grading)
    with pytest.raises(VerificationExecutionError):
        run_verification(cfg, tmp_path / "out", media=False)


def test_invalid_end_on_settled_and_timeout_refused(tmp_path: Path) -> None:
    cfg = _write_config(tmp_path, end_on_settled="yes")
    with pytest.raises(VerificationExecutionError):
        run_verification(cfg, tmp_path / "out", media=False)

    cfg_ok = _write_config(tmp_path, end_on_settled=True)
    with pytest.raises(VerificationExecutionError):
        run_verification(cfg_ok, tmp_path / "out", media=False, live_finish_timeout_s=0)


def test_stop_record_schema_accepts_verdict_settled_and_live_schema_refuses_unknown_keys() -> None:
    check_record(
        STOP_RECORD_SCHEMA,
        {
            "outcome": "execution-error",
            "planned_steps": 10,
            "control_calls": 4,
            "end": {"reason": "verdict-settled", "tick": 3, "detail": "scenario: fall"},
            "error": "simulator ignored EndTrial",
        },
    )
    with pytest.raises(RecordSchemaError):
        check_record(
            LIVE_RECORD_SCHEMA,
            {
                "protocol": LIVE_PROTOCOL,
                "end_on_settled": True,
                "delivered_ticks": 1,
                "stop_event": None,
                "evaluators": [],
                "unexpected": True,
            },
        )


def test_early_end_keeps_video_and_evaluator_results_within_one_second(
    live_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A falling trial ends within 1 s of the fall, keeping video and evaluator results (#138)."""
    monkeypatch.setenv("LIVE_EVAL_MODE", "fall")
    monkeypatch.setenv("LIVE_SIM_FALL_TICK", "3")
    monkeypatch.setenv("LIVE_ROBOT_SLEEP_MS", "5")

    cfg = _write_config(live_env["tmp_path"], duration_s=5.0)  # 250 steps if not ended early
    outcome = run_verification(cfg, live_env["out"], robot="livebot", sim="livesim", media=True)

    assert outcome.verdict == "FAIL"
    run_dir = outcome.result_path.parent
    verify_run(run_dir)
    assert_conforms(run_dir)

    trial_doc = _load_trial_doc(run_dir)
    assert trial_doc["end"] == "verdict-settled"
    obs = trial_doc["observations"]
    assert obs[-1]["time_s"] < 5.0

    live_record = json.loads((run_dir / LIVE_RECORD_FILE).read_text("utf-8"))
    stop_event = live_record["stop_event"]
    assert stop_event is not None
    assert stop_event["reason"] == "verdict-settled"
    trigger_time_s = obs[stop_event["trigger_tick"] - 1]["time_s"]
    end_time_s = obs[-1]["time_s"]
    assert 0.0 <= end_time_s - trigger_time_s <= 1.0

    # Named live-record role, video artifact, and evaluator results are all preserved.
    artifacts = outcome.result["artifacts"]
    live_arts = [a for a in artifacts if a["role"] == "live-record"]
    video_arts = [a for a in artifacts if a["role"] == "video"]
    eval_arts = [a for a in artifacts if a["role"] == "evaluator-result"]
    assert len(live_arts) == 1
    assert len(video_arts) == 1
    assert (run_dir / video_arts[0]["path"]).stat().st_size > 0
    assert len(eval_arts) == 1
    assert (run_dir / eval_arts[0]["path"]).is_file()
