# SPDX-License-Identifier: Apache-2.0
"""The verifier runs against livingproof-sim with or without the stop names (verifier#73).

livingproof-sim's next major (sim#38) removes ``StopRequest``, ``StopRequested``,
``STOP_REASON_PATTERN``, the ``mission-failure`` outcome and ``classify_run(requested=)``.
This verifier must keep working with today's livingproof-sim and with that major, so it
can be released first. Each check runs in a fresh interpreter whose ``livingproof_sim`` has
those names removed and whose ``classify_run`` accepts only the keywords both majors share.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REMOVED = ("StopRequest", "StopRequested", "STOP_REASON_PATTERN")

SCRIPT = textwrap.dedent(
    """\
    import json, sys
    from pathlib import Path

    import livingproof_sim

    for name in REMOVED:
        if hasattr(livingproof_sim, name):
            delattr(livingproof_sim, name)
    shared = livingproof_sim.classify_run

    def classify_run(*, planned_steps, control_calls, raised=None):
        return shared(planned_steps=planned_steps, control_calls=control_calls, raised=raised)

    livingproof_sim.classify_run = classify_run

    from livingproof_verifier import runner

    mode, config, out = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    if mode == "short":
        resolve = runner._resolve_sim

        def resolve_short(name):
            sim, info = resolve(name)

            class Short:
                def setup(self, cfg):
                    sim.setup(cfg)

                def run(self, trial):
                    return sim.run(trial)

                def run_with_robot(self, trial, robot):
                    return sim.run_with_robot({**trial, "steps": trial["steps"] - 1}, robot)

                def stop(self):
                    sim.stop()

            return Short(), info

        runner._resolve_sim = resolve_short
    try:
        outcome = runner.run_verification(config, out, robot="mock", sim="mock")
        print(json.dumps({"verdict": outcome.verdict}))
    except runner.VerificationExecutionError:
        print(json.dumps({"verdict": "execution-error"}))
    """
).replace("REMOVED", repr(REMOVED))


EVALUATOR = textwrap.dedent(
    """\
    import argparse, json
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
    """
)


def _config(tmp_path: Path) -> Path:
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "compat_eval.py").write_text(EVALUATOR, encoding="utf-8")
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "compat",
                "grading": "robot",
                "entrypoint": {"module": "compat_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps({"format": "livingproof-hallway-evidence/2.0.0", "trials": {"count": 1}}),
        encoding="utf-8",
    )
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "format": "livingproof-verifier-config/1.0.0",
                "trial": {
                    "name": "compat",
                    "evidence_manifest": "manifest.json",
                    "duration_s": 0.2,
                },
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(tmp_path: Path, mode: str) -> tuple[dict, Path]:
    out = tmp_path / "out"
    config = _config(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "mods")}
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT, mode, str(config), str(out)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    (run_json,) = out.glob("runs/*/run.json")
    return json.loads(done.stdout.strip().splitlines()[-1]), run_json


def test_a_completed_loop_runs_without_the_stop_names(tmp_path):
    result, run_json = _run(tmp_path, "completed")
    assert result == {"verdict": "PASS"}
    run = json.loads(run_json.read_text(encoding="utf-8"))
    assert not any(item["role"] == "stop-record" for item in run["artifacts"])


def test_an_execution_error_is_recorded_without_the_stop_names(tmp_path):
    result, run_json = _run(tmp_path, "short")
    assert result == {"verdict": "execution-error"}
    run = json.loads(run_json.read_text(encoding="utf-8"))
    assert run["verdict"] == "INCONCLUSIVE"
    (artifact,) = [item for item in run["artifacts"] if item["role"] == "stop-record"]
    record = json.loads((run_json.parent / artifact["path"]).read_text(encoding="utf-8"))
    assert set(record) == {"outcome", "planned_steps", "control_calls", "end", "error"}
    assert record["outcome"] == "execution-error"
    assert (record["planned_steps"], record["control_calls"], record["end"]) == (10, 9, None)


@pytest.mark.parametrize("name", ["_request_stop"])
def test_the_evaluator_stop_hook_is_gone(name):
    from livingproof_verifier import runner

    assert not hasattr(runner, name)
