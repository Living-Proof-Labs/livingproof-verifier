# SPDX-License-Identifier: Apache-2.0
"""Enforce robot manifest scenarios declaration (scenario_supported -> UNSUPPORTED, #152)."""

from __future__ import annotations

import inspect
import json
import shutil
import sys
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    ROBOT_MANIFEST_FORMAT,
    VerificationExecutionError,
    run_verification,
)
from livingproof_verifier.scenario import requires_scenario_supported
from livingproof_verifier.update_evaluator import grade_revision

FIXTURES = Path(__file__).resolve().parent / "fixtures"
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

SPY_SIM = textwrap.dedent(
    """\
    import json
    import os
    from livingproof_sim import SimulationObservation

    with open(os.environ["SPY_IMPORT_LOG"], "a", encoding="utf-8") as handle:
        handle.write("imported\\n")

    class SpySimulator:
        def _log(self, event):
            with open(os.environ["SPY_LOG"], "a", encoding="utf-8") as handle:
                handle.write(event + "\\n")

        def setup(self, config):
            self._log("setup")

        def run(self, trial):
            self._log("run")
            return [SimulationObservation(step=0, time_s=0.0, values={"base_pose": {"position": [0.0, 0.0, 0.0]}})]

        def stop(self):
            self._log("stop")

    def build():
        return SpySimulator()
    """
)

PROBE_ROBOT = textwrap.dedent(
    """\
    import os
    from livingproof_robot import RobotCapability, RobotObservation

    with open(os.environ["ROBOT_IMPORT_LOG"], "a", encoding="utf-8") as handle:
        handle.write("imported\\n")

    class ProbeRobot:
        def capabilities(self):
            return [RobotCapability(name="walk")]

        def apply(self, inputs):
            return None

        def observe(self):
            return RobotObservation(time_s=0.0, values={})

    def build():
        return ProbeRobot()
    """
)

UNSET = object()


def _cli_runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _install_plugins(
    tmp_path: Path,
    monkeypatch,
    *,
    manifest: object = UNSET,
    manifest_raw: str | None = None,
    stray_manifest: dict | None = None,
    editable_manifest: dict | None = None,
) -> dict[str, Path]:
    plugin = tmp_path / "plugins"
    sim_dist = plugin / "probe_sim-1.2.3.dist-info"
    sim_dist.mkdir(parents=True)
    (sim_dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: probe-sim\nVersion: 1.2.3\n", encoding="utf-8"
    )
    (sim_dist / "entry_points.txt").write_text("[livingproof.sims]\nprobe = probe_sim:build\n")
    (plugin / "probe_sim.py").write_text(SPY_SIM, encoding="utf-8")
    (plugin / "scenario_eval.py").write_text(EVALUATOR, encoding="utf-8")

    robot_pkg = plugin / "probe_robot_pkg"
    data_dir = robot_pkg / "_runtime_data"
    configs_dir = data_dir / "configurations"
    configs_dir.mkdir(parents=True)
    robot_profile = json.loads((FIXTURES / "scenario" / "robot-profile.json").read_text("utf-8"))
    robot_profile["id"] = "probe-robot"
    robot_profile["configurations"] = [
        {"name": "stock", "version": "1.0.0", "path": "configurations/stock.json"}
    ]
    (data_dir / "robot.json").write_text(json.dumps(robot_profile), encoding="utf-8")
    shutil.copy(FIXTURES / "scenario" / "configuration-profile.json", configs_dir / "stock.json")
    (plugin / "probe_robot.py").write_text(PROBE_ROBOT, encoding="utf-8")

    record_lines = [
        "probe_robot.py,,",
        "probe_robot_pkg/_runtime_data/robot.json,,",
        "probe_robot_pkg/_runtime_data/configurations/stock.json,,",
    ]
    if manifest_raw is not None:
        (data_dir / "manifest.json").write_text(manifest_raw, encoding="utf-8")
        record_lines.append("probe_robot_pkg/_runtime_data/manifest.json,,")
    elif manifest is not UNSET:
        (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        record_lines.append("probe_robot_pkg/_runtime_data/manifest.json,,")
    if stray_manifest is not None:
        (plugin / "manifest.json").write_text(json.dumps(stray_manifest), encoding="utf-8")
        record_lines.insert(0, "manifest.json,,")

    robot_dist = plugin / "livingproof_probe_robot-2.0.0.dist-info"
    robot_dist.mkdir(parents=True)
    (robot_dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: livingproof-probe-robot\nVersion: 2.0.0\n",
        encoding="utf-8",
    )
    (robot_dist / "entry_points.txt").write_text(
        "[livingproof.robots]\nprobe-robot = probe_robot:build\n", encoding="utf-8"
    )
    (robot_dist / "RECORD").write_text("\n".join(record_lines) + "\n", encoding="utf-8")
    if editable_manifest is not None:
        repo_root = tmp_path / "editable-robot"
        repo_root.mkdir()
        (repo_root / "manifest.json").write_text(json.dumps(editable_manifest), encoding="utf-8")
        (robot_dist / "direct_url.json").write_text(
            json.dumps({"url": repo_root.as_uri(), "dir_info": {"editable": True}}),
            encoding="utf-8",
        )

    monkeypatch.syspath_prepend(str(plugin))
    monkeypatch.setenv("PYTHONPATH", str(plugin))
    sys.modules.pop("probe_sim", None)
    sys.modules.pop("probe_robot", None)
    logs = {
        "spy": tmp_path / "spy.log",
        "spy_import": tmp_path / "spy-import.log",
        "robot_import": tmp_path / "robot-import.log",
        "eval_received": plugin / "received.json",
    }
    monkeypatch.setenv("SPY_LOG", str(logs["spy"]))
    monkeypatch.setenv("SPY_IMPORT_LOG", str(logs["spy_import"]))
    monkeypatch.setenv("ROBOT_IMPORT_LOG", str(logs["robot_import"]))
    return logs


def _write_config(
    tmp_path: Path,
    *,
    scenario: str = "walk-hallway-backward-return@0.1.0",
    world: dict | None = None,
    sim: str | None = "probe@1.2.3",
    provenance: object = UNSET,
) -> Path:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    eval_path = cfg_dir / "eval.json"
    eval_path.write_text(
        json.dumps(
            {
                "id": "scenario-eval",
                "grading": "robot",
                "entrypoint": {"module": "scenario_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
                "result": "test/1",
            }
        ),
        encoding="utf-8",
    )
    if world is None:
        world = {"id": "hallway-open", "version": "0.2.0"}
    trial: dict[str, object] = {
        "scenario": scenario,
        "robot": "probe-robot@2.0.0",
        "configuration": "stock",
        "world": world,
    }
    if sim is not None:
        trial["sim"] = sim
    doc: dict[str, object] = {
        "format": CONFIG_FORMAT,
        "trial": trial,
        "evaluators": [{"descriptor": "eval.json"}],
    }
    if provenance is not UNSET:
        doc["provenance"] = provenance
    cfg_path = cfg_dir / "verifier.json"
    cfg_path.write_text(json.dumps(doc), encoding="utf-8")
    return cfg_path


def _manifest(scenarios: list[str] | object = UNSET) -> dict:
    doc: dict = {"format": ROBOT_MANIFEST_FORMAT, "robot": "probe-robot"}
    if scenarios is not UNSET:
        doc["scenarios"] = scenarios
    return doc


def test_requires_scenario_supported_matches_spec_rule():
    assert requires_scenario_supported({"command": None, "preconditions": {"fits_width": {}}})
    assert requires_scenario_supported({"preconditions": {"fits_width": {}}})
    assert requires_scenario_supported(
        {"command": {"mode": "constant"}, "preconditions": {"scenario_supported": {}}}
    )
    assert not requires_scenario_supported(
        {"command": {"mode": "constant"}, "preconditions": {"fits_width": {}}}
    )


def test_undeclared_scenario_returns_unsupported_without_running_robot_sim_or_evaluators(
    tmp_path: Path, monkeypatch
):
    logs = _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    cfg_path = _write_config(tmp_path)
    out = tmp_path / "results"

    outcome = run_verification(cfg_path, out)

    assert outcome.verdict == "UNSUPPORTED"
    assert not logs["robot_import"].exists()
    assert not logs["spy_import"].exists()
    assert not logs["spy"].exists()
    assert not logs["eval_received"].exists()
    assert "probe_robot" not in sys.modules
    assert "probe_sim" not in sys.modules

    run_dir = outcome.result_path.parent
    run_doc = verify_run(run_dir).manifest
    assert_conforms(out)
    assert run_doc["verdict"] == "UNSUPPORTED"
    assert run_doc["evaluators"] == []
    assert run_doc["preconditions"] == [
        {
            "name": "scenario_supported",
            "met": False,
            "detail": "walk-hallway-backward-return is not named by the robot manifest scenarios",
        }
    ]
    assert run_doc["scenario"]["id"] == "walk-hallway-backward-return"
    assert run_doc["scenario"]["version"] == "0.1.0"
    assert run_doc["world"]["id"] == "hallway-open"
    assert run_doc["provenance"]["robot"]["name"] == "probe-robot"
    assert run_doc["provenance"]["robot"]["version"] == "2.0.0"
    assert run_doc["provenance"]["simulator"]["name"] == "probe"
    assert run_doc["provenance"]["simulator"]["version"] == "1.2.3"

    evidence_manifest = json.loads(
        (run_dir / "evidence-manifest" / "manifest.json").read_text(encoding="utf-8")
    )
    assert "trial" not in evidence_manifest
    assert evidence_manifest["trials"] == {"results": []}
    assert evidence_manifest["preconditions"] == run_doc["preconditions"]
    assert evidence_manifest["scenario"] == "walk-hallway-backward-return@0.1.0"
    artifact_roles = {item["role"] for item in run_doc["artifacts"]}
    assert not ({"observation", "video", "stop-record", "x-boundary-check"} & artifact_roles)
    index_doc = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index_doc["runs"][0]["verdict"] == "UNSUPPORTED"


def test_cli_exits_0_and_reports_unsupported_outputs(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    cfg_path = _write_config(tmp_path)
    out = tmp_path / "results"
    result_file = tmp_path / "result.txt"
    gh_output = tmp_path / "gh.out"

    res = _cli_runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(cfg_path),
            "--output",
            str(out),
            "--result-file",
            str(result_file),
            "--github-output",
            str(gh_output),
        ],
    )

    assert res.exit_code == 0, res.output
    assert "UNSUPPORTED: precondition scenario_supported unmet" in res.output
    assert "no trials run" in res.output
    assert "verdict=UNSUPPORTED" in result_file.read_text(encoding="utf-8")
    assert "verdict=UNSUPPORTED" in gh_output.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("kwargs", "detail_fragment"),
    [
        ({"manifest": _manifest()}, "manifest has no 'scenarios' list"),
        ({"manifest": _manifest([])}, "is not named by the robot manifest scenarios"),
        ({}, "does not bundle manifest.json"),
    ],
    ids=["missing-scenarios-key", "empty-scenarios-list", "missing-manifest-file"],
)
def test_absent_scenarios_or_manifest_is_unsupported(
    tmp_path: Path, monkeypatch, kwargs: dict, detail_fragment: str
):
    logs = _install_plugins(tmp_path, monkeypatch, **kwargs)
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    assert outcome.verdict == "UNSUPPORTED"
    assert not logs["robot_import"].exists()
    assert not logs["spy_import"].exists()
    assert detail_fragment in outcome.result["preconditions"][0]["detail"]


def test_unsupported_without_sim_omits_simulator_provenance(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    outcome = run_verification(_write_config(tmp_path, sim=None), tmp_path / "results")
    assert outcome.verdict == "UNSUPPORTED"
    assert "simulator" not in outcome.result["provenance"]


def test_declared_scenario_runs_normally(tmp_path: Path, monkeypatch):
    logs = _install_plugins(
        tmp_path, monkeypatch, manifest=_manifest(["walk-hallway-backward-return"])
    )
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    assert outcome.verdict == "PASS"
    assert logs["robot_import"].exists()
    assert logs["spy_import"].exists()
    assert logs["eval_received"].exists()
    assert "preconditions" not in outcome.result


def test_command_scenario_without_precondition_ignores_manifest_scenarios(
    tmp_path: Path, monkeypatch
):
    logs = _install_plugins(tmp_path, monkeypatch, manifest=_manifest())
    outcome = run_verification(
        _write_config(tmp_path, scenario="walk-hallway@0.2.0"), tmp_path / "results"
    )
    assert outcome.verdict == "PASS"
    assert logs["robot_import"].exists()
    assert logs["eval_received"].exists()


def test_editable_direct_url_manifest_is_checked(tmp_path: Path, monkeypatch):
    _install_plugins(
        tmp_path, monkeypatch, editable_manifest=_manifest(["walk-hallway-backward-return"])
    )
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    assert outcome.verdict == "PASS"


def test_non_editable_direct_url_manifest_is_ignored(tmp_path: Path, monkeypatch):
    _install_plugins(
        tmp_path, monkeypatch, editable_manifest=_manifest(["walk-hallway-backward-return"])
    )
    direct = tmp_path / "plugins" / "livingproof_probe_robot-2.0.0.dist-info" / "direct_url.json"
    doc = json.loads(direct.read_text(encoding="utf-8"))
    doc["dir_info"]["editable"] = False
    direct.write_text(json.dumps(doc), encoding="utf-8")
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    assert outcome.verdict == "UNSUPPORTED"


def test_manifest_beside_robot_json_wins_over_stray_manifest(tmp_path: Path, monkeypatch):
    _install_plugins(
        tmp_path,
        monkeypatch,
        manifest=_manifest(["walk-hallway"]),
        stray_manifest=_manifest(["walk-hallway-backward-return"]),
    )
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    assert outcome.verdict == "UNSUPPORTED"


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"manifest_raw": "{not json"}, "invalid 'manifest.json'"),
        ({"manifest": ["walk-hallway"]}, "must be a JSON object"),
        (
            {"manifest": {"format": "other/1", "scenarios": []}},
            "expected 'livingproof-robot-manifest/0.1'",
        ),
        ({"manifest": _manifest(None)}, "list of non-empty strings"),
        ({"manifest": _manifest("walk-hallway")}, "list of non-empty strings"),
        ({"manifest": _manifest([123])}, "list of non-empty strings"),
        ({"manifest": _manifest([""])}, "list of non-empty strings"),
        ({"manifest": _manifest(["   "])}, "list of non-empty strings"),
    ],
)
def test_invalid_manifest_is_execution_error_not_unsupported(
    tmp_path: Path, monkeypatch, kwargs: dict, pattern: str
):
    _install_plugins(tmp_path, monkeypatch, **kwargs)
    out = tmp_path / "results"
    with pytest.raises(VerificationExecutionError, match=pattern):
        run_verification(_write_config(tmp_path), out)
    assert not out.exists()


def test_non_utf8_manifest_is_execution_error(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    manifest_file = tmp_path / "plugins" / "probe_robot_pkg" / "_runtime_data" / "manifest.json"
    manifest_file.write_bytes(b"\xff\xfe")
    out = tmp_path / "results"
    with pytest.raises(VerificationExecutionError, match="invalid 'manifest.json'"):
        run_verification(_write_config(tmp_path), out)
    assert not out.exists()


def test_version_mismatched_sim_fails_even_when_scenario_unsupported(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    out = tmp_path / "results"
    with pytest.raises(VerificationExecutionError, match="installed at version 1.2.3, not 9.9.9"):
        run_verification(_write_config(tmp_path, sim="probe@9.9.9"), out)
    assert not out.exists()


def test_invalid_provenance_fails_before_writing_unsupported_run(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    out = tmp_path / "results"
    with pytest.raises(VerificationExecutionError, match="provenance"):
        run_verification(_write_config(tmp_path, provenance="bad"), out)
    assert not out.exists()


def test_grade_revision_refuses_unsupported_run(tmp_path: Path, monkeypatch):
    _install_plugins(tmp_path, monkeypatch, manifest=_manifest(["walk-hallway"]))
    outcome = run_verification(_write_config(tmp_path), tmp_path / "results")
    result_rel = "evaluators/review/result.json"
    result_path = tmp_path / result_rel
    result_path.parent.mkdir(parents=True)
    result_path.write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
    bundle = tmp_path / "bundle.json"
    bundle.write_text(
        json.dumps(
            [
                {
                    "evaluator": {
                        "id": "review",
                        "title": "Review",
                        "version": "1.0.0",
                        "participation": "grading",
                        "verdict": "PASS",
                    },
                    "files": [
                        {
                            "path": result_rel,
                            "role": "evaluator-result",
                            "title": "Review result",
                            "description": "Synthetic review result.",
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Cannot grade a revision with verdict 'UNSUPPORTED'"):
        grade_revision(outcome.result_path.parent, bundle, tmp_path / "next")
