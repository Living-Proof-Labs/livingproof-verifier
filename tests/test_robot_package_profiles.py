# SPDX-License-Identifier: Apache-2.0
"""Tests for resolving robot and configuration profiles from installed robot packages (#108)."""

from __future__ import annotations

import inspect
import json
import shutil
import sys
import textwrap
from importlib.metadata import version as dist_version
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification
from livingproof_verifier.scenario import resolve_scenario

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "scenario"
SCENARIO = "walk-hallway@0.3.0"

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

SPY_SIM = textwrap.dedent(
    """\
    import json
    import os

    from livingproof_sim import SimulationObservation

    AT_ORIGIN = {"base_pose": {"position": [0.0, 0.0, 0.0]}}

    class SpySim:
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
        return SpySim()
    """
)


def _runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _install_spy_sim(tmp_path: Path, monkeypatch) -> Path:
    plugin = tmp_path / "spy-sim-pkg"
    dist = plugin / "spy_sim-0.0.1.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: spy-sim\nVersion: 0.0.1\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text("[livingproof.sims]\nspy = spy_sim:build\n", "utf-8")
    (plugin / "spy_sim.py").write_text(SPY_SIM, encoding="utf-8")
    (plugin / "eval_mod.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(plugin))
    monkeypatch.setenv("PYTHONPATH", str(plugin))
    sys.modules.pop("spy_sim", None)
    log = tmp_path / "spy.log"
    monkeypatch.setenv("SPY_LOG", str(log))
    return log


def _register_robot_package(
    root: Path,
    monkeypatch,
    *,
    dist_name: str = "livingproof-unitree-g1",
    pkg_dir: str = "lpl_g1",
    data_subdir: str = "_runtime_data",
    entry_name: str = "g1",
    version: str = "5.0.10",
    editable: bool = False,
    robot_doc: dict | None = None,
    configs: dict[str, dict | str] | None = None,
    include_robot_json: bool = True,
    raw_robot_json: str | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    dist_info = root / f"{dist_name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {dist_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        f"[livingproof.robots]\n{entry_name} = {pkg_dir}.robot:make_robot\n",
        encoding="utf-8",
    )
    mod_pkg = root / pkg_dir
    mod_pkg.mkdir(parents=True)
    (mod_pkg / "__init__.py").write_text("", encoding="utf-8")
    (mod_pkg / "robot.py").write_text(
        textwrap.dedent(
            """\
            import os
            from livingproof_robot import RobotCapability, RobotObservation

            if os.environ.get("FAIL_ON_IMPORT") == "1":
                raise AssertionError("provider module must not be imported on version mismatch")

            class FakeRobotPkg:
                def capabilities(self):
                    return [RobotCapability(name="locomotion", version="1.0")]
                def apply(self, inputs):
                    pass
                def observe(self):
                    return RobotObservation(time_s=0.0, values={"tick": 1})

            def make_robot():
                return FakeRobotPkg()
            """
        ),
        encoding="utf-8",
    )

    if include_robot_json:
        if robot_doc is None:
            robot_doc = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
        if configs is None:
            playground_doc = json.loads(
                (FIXTURES / "configuration-profile.json").read_text(encoding="utf-8")
            )
            stock_doc = json.loads(json.dumps(playground_doc))
            stock_doc["name"] = "stock"
            stock_doc["locomotion"]["fall_base_height"]["value"] = 0.42
            configs = {"playground": playground_doc, "stock": stock_doc}

        base = root / "editable-checkout" if editable else mod_pkg / data_subdir
        cfg_dir = base / "configurations"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        record_lines: list[str] = []

        robot_text = (
            raw_robot_json if raw_robot_json is not None else json.dumps(robot_doc, indent=2)
        )
        (base / "robot.json").write_text(robot_text, encoding="utf-8")
        if not editable:
            record_lines.append(f"{pkg_dir}/{data_subdir}/robot.json,,")

        for name, content in configs.items():
            cfg_file = cfg_dir / f"{name}.json"
            text = content if isinstance(content, str) else json.dumps(content, indent=2)
            cfg_file.write_text(text, encoding="utf-8")
            if not editable:
                record_lines.append(f"{pkg_dir}/{data_subdir}/configurations/{name}.json,,")

        if editable:
            (dist_info / "direct_url.json").write_text(
                json.dumps({"url": base.resolve().as_uri(), "dir_info": {"editable": True}}),
                encoding="utf-8",
            )
        else:
            (dist_info / "RECORD").write_text("\n".join(record_lines) + "\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(root))
    sys.modules.pop(pkg_dir, None)
    sys.modules.pop(f"{pkg_dir}.robot", None)
    return root


def _setup_workspace(tmp_path: Path, monkeypatch, **trial_extra) -> dict[str, Path]:
    log = _install_spy_sim(tmp_path, monkeypatch)
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    shutil.copy(FIXTURES / "hallway-open-0.9.0.json", ws_dir / "hallway-open.json")
    eval_path = ws_dir / "eval.json"
    eval_path.write_text(
        json.dumps(
            {
                "id": "eval",
                "grading": "robot",
                "entrypoint": {"module": "eval_mod"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    config_path = ws_dir / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "pkg-profile-trial", **trial_extra},
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    return {"dir": ws_dir, "config": config_path, "out": tmp_path / "out", "log": log}


def _recorded_manifest(outcome) -> dict:
    (path,) = outcome.result_path.parent.glob("evidence-manifest/manifest.json")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("editable", "data_subdir"),
    [(False, "_runtime_data"), (False, "_data"), (True, "_runtime_data")],
    ids=["wheel-runtime-data", "wheel-data", "editable-direct-url"],
)
def test_g1_walk_hallway_without_profile_paths_matches_vendored_limits(
    tmp_path, monkeypatch, editable, data_subdir
):
    _register_robot_package(
        tmp_path / "g1-pkg",
        monkeypatch,
        version="5.0.10",
        editable=editable,
        data_subdir=data_subdir,
    )
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        configuration="playground",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json", "id": "hallway-open", "version": "0.9.0"},
    )
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["robot"]["name"] == "g1"

    expected = resolve_scenario(
        SCENARIO,
        world={
            "spec": json.loads((FIXTURES / "hallway-open-0.9.0.json").read_text(encoding="utf-8")),
            "sha256": outcome.result["world"]["sha256"],
        },
        robot_profile=json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8")),
        configuration_profile=json.loads(
            (FIXTURES / "configuration-profile.json").read_text(encoding="utf-8")
        ),
    )
    manifest = _recorded_manifest(outcome)
    assert manifest["scenario"] == expected.ref
    assert manifest["parameters"] == expected.parameters
    assert manifest["world"] == expected.world
    verify_run(outcome.result_path.parent)
    assert_conforms(ws["out"])


def test_selects_non_default_configuration_from_package(tmp_path, monkeypatch):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        configuration="stock",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    outcome = run_verification(ws["config"], ws["out"])
    manifest = _recorded_manifest(outcome)
    assert manifest["parameters"]["fall_base_height"] == 0.42
    assert manifest["parameters"]["fall_height"] == 0.42


def test_explicit_profile_paths_keep_working_alongside_robot_ref(tmp_path, monkeypatch):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        robot_profile="custom-robot.json",
        configuration_profile="custom-config.json",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    custom_robot = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
    custom_robot["dimensions"]["width"]["value"] = 0.8
    (ws["dir"] / "custom-robot.json").write_text(json.dumps(custom_robot), encoding="utf-8")

    custom_cfg = json.loads((FIXTURES / "configuration-profile.json").read_text(encoding="utf-8"))
    custom_cfg["locomotion"]["fall_base_height"]["value"] = 0.33
    (ws["dir"] / "custom-config.json").write_text(json.dumps(custom_cfg), encoding="utf-8")

    outcome = run_verification(ws["config"], ws["out"])
    manifest = _recorded_manifest(outcome)
    assert manifest["parameters"]["robot_width"] == 0.8
    assert manifest["parameters"]["fall_height"] == 0.33


def test_explicit_robot_profile_with_named_configuration_uses_package_configuration(
    tmp_path, monkeypatch
):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        robot_profile="custom-robot.json",
        configuration="stock",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    custom_robot = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
    custom_robot["dimensions"]["width"]["value"] = 0.7
    (ws["dir"] / "custom-robot.json").write_text(json.dumps(custom_robot), encoding="utf-8")

    outcome = run_verification(ws["config"], ws["out"])
    manifest = _recorded_manifest(outcome)
    assert manifest["parameters"]["robot_width"] == 0.7
    assert manifest["parameters"]["fall_height"] == 0.42


def test_missing_configuration_name_fails_with_exit_1_before_sim_setup(tmp_path, monkeypatch):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    res = _runner().invoke(
        verify, ["run", "--config", str(ws["config"]), "--output", str(ws["out"])]
    )
    assert res.exit_code == 1
    assert "trial.configuration_profile" in res.stderr
    assert "trial.configuration" in res.stderr
    assert not ws["out"].exists()
    assert not ws["log"].exists()


@pytest.mark.parametrize("with_scenario", [True, False], ids=["with-scenario", "no-scenario"])
def test_unknown_configuration_name_fails_with_exit_1_before_sim_setup(
    tmp_path, monkeypatch, with_scenario
):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    extra = (
        {"scenario": SCENARIO, "world": {"document": "hallway-open.json"}} if with_scenario else {}
    )
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        robot="unitree-g1@5.0.10",
        configuration="nonexistent",
        sim="spy@0.0.1",
        **extra,
    )
    res = _runner().invoke(
        verify, ["run", "--config", str(ws["config"]), "--output", str(ws["out"])]
    )
    assert res.exit_code == 1
    assert "Unknown configuration 'nonexistent'" in res.stderr
    assert "playground, stock" in res.stderr
    assert not ws["out"].exists()
    assert not ws["log"].exists()


def test_missing_robot_package_or_version_mismatch_fails_before_sim_setup(tmp_path, monkeypatch):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")

    missing = _setup_workspace(
        tmp_path / "missing-pkg",
        monkeypatch,
        scenario=SCENARIO,
        robot="no-such-robot@1.0.0",
        configuration="playground",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    res_missing = _runner().invoke(
        verify, ["run", "--config", str(missing["config"]), "--output", str(missing["out"])]
    )
    assert res_missing.exit_code == 1
    assert "Unknown robot 'no-such-robot'" in res_missing.stderr
    assert not missing["out"].exists()
    assert not missing["log"].exists()

    monkeypatch.setenv("FAIL_ON_IMPORT", "1")
    mismatch = _setup_workspace(
        tmp_path / "mismatch",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.9",
        configuration="playground",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    res_mismatch = _runner().invoke(
        verify, ["run", "--config", str(mismatch["config"]), "--output", str(mismatch["out"])]
    )
    assert res_mismatch.exit_code == 1
    assert "installed at version 5.0.10, not 5.0.9" in res_mismatch.stderr
    assert not mismatch["out"].exists()
    assert not mismatch["log"].exists()


def test_robot_package_without_bundled_profiles_is_refused(tmp_path, monkeypatch):
    mock_ver = dist_version("livingproof-robot")
    ws = _setup_workspace(
        tmp_path / "mock-cfg",
        monkeypatch,
        scenario=SCENARIO,
        robot=f"mock@{mock_ver}",
        configuration="playground",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    res = _runner().invoke(
        verify, ["run", "--config", str(ws["config"]), "--output", str(ws["out"])]
    )
    assert res.exit_code == 1
    assert "does not bundle a robot profile" in res.stderr
    assert not ws["out"].exists()
    assert not ws["log"].exists()


@pytest.mark.parametrize(
    ("trial_extra", "expected_error"),
    [
        (
            {"configuration": 7, "robot": "unitree-g1@5.0.10"},
            "'trial.configuration' must be a string",
        ),
        ({"configuration": "  ", "robot": "unitree-g1@5.0.10"}, "must be a non-empty string"),
        ({"configuration": "playground"}, "requires 'trial.robot'"),
        (
            {
                "robot": "unitree-g1@5.0.10",
                "configuration": "playground",
                "configuration_profile": "cfg.json",
            },
            "must not set both 'trial.configuration' and 'trial.configuration_profile'",
        ),
    ],
)
def test_invalid_configuration_settings_fail_before_sim_setup(
    tmp_path, monkeypatch, trial_extra, expected_error
):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(tmp_path / "run", monkeypatch, sim="spy@0.0.1", **trial_extra)
    (ws["dir"] / "cfg.json").write_text("{}", encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match=expected_error):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()
    assert not ws["log"].exists()


@pytest.mark.parametrize(
    ("bad_path", "message"),
    [
        ("../escape.json", "unsafe path"),
        ("/etc/passwd", "unsafe path"),
        ("configurations/missing.json", "profile not found"),
    ],
)
def test_bad_bundled_configuration_path_fails_before_sim_setup(
    tmp_path, monkeypatch, bad_path, message
):
    robot_doc = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
    robot_doc["configurations"] = [{"name": "playground", "path": bad_path}]
    _register_robot_package(
        tmp_path / "g1-pkg",
        monkeypatch,
        version="5.0.10",
        robot_doc=robot_doc,
        configs={},
    )
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        robot="unitree-g1@5.0.10",
        configuration="playground",
        sim="spy@0.0.1",
    )
    with pytest.raises(VerificationExecutionError, match=message):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()
    assert not ws["log"].exists()


def test_corrupt_bundled_robot_json_is_refused(tmp_path, monkeypatch):
    _register_robot_package(
        tmp_path / "g1-pkg",
        monkeypatch,
        version="5.0.10",
        raw_robot_json="{not json",
        configs={},
    )
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        robot="unitree-g1@5.0.10",
        configuration="playground",
        sim="spy@0.0.1",
    )
    with pytest.raises(VerificationExecutionError, match="invalid 'robot.json'"):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()
    assert not ws["log"].exists()


def test_symlink_escaping_robot_package_dir_is_refused(tmp_path, monkeypatch):
    outside = tmp_path / "outside.json"
    outside.write_text('{"locomotion": {"fall_base_height": {"value": 0.5, "unit": "m"}}}', "utf-8")
    robot_doc = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
    robot_doc["configurations"] = [{"name": "playground", "path": "configurations/escape.json"}]
    pkg_root = _register_robot_package(
        tmp_path / "g1-pkg",
        monkeypatch,
        version="5.0.10",
        robot_doc=robot_doc,
        configs={},
    )
    link = pkg_root / "lpl_g1" / "_runtime_data" / "configurations" / "escape.json"
    link.symlink_to(outside)
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        robot="unitree-g1@5.0.10",
        configuration="playground",
        sim="spy@0.0.1",
    )
    with pytest.raises(VerificationExecutionError, match="escapes the robot profile directory"):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()
    assert not ws["log"].exists()


def test_nul_byte_in_bundled_configuration_path_fails_cleanly(tmp_path, monkeypatch):
    robot_doc = json.loads((FIXTURES / "robot-profile.json").read_text(encoding="utf-8"))
    robot_doc["configurations"] = [{"name": "playground", "path": "configurations/bad\x00.json"}]
    _register_robot_package(
        tmp_path / "g1-pkg",
        monkeypatch,
        version="5.0.10",
        robot_doc=robot_doc,
        configs={},
    )
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        robot="unitree-g1@5.0.10",
        configuration="playground",
        sim="spy@0.0.1",
    )
    res = _runner().invoke(
        verify, ["run", "--config", str(ws["config"]), "--output", str(ws["out"])]
    )
    assert res.exit_code == 1
    assert "unsafe path" in res.stderr
    assert not ws["out"].exists()
    assert not ws["log"].exists()


def test_package_robot_profile_with_explicit_configuration_profile(tmp_path, monkeypatch):
    _register_robot_package(tmp_path / "g1-pkg", monkeypatch, version="5.0.10")
    ws = _setup_workspace(
        tmp_path / "run",
        monkeypatch,
        scenario=SCENARIO,
        robot="unitree-g1@5.0.10",
        configuration_profile="custom-config.json",
        sim="spy@0.0.1",
        world={"document": "hallway-open.json"},
    )
    custom_cfg = json.loads((FIXTURES / "configuration-profile.json").read_text(encoding="utf-8"))
    custom_cfg["locomotion"]["fall_base_height"]["value"] = 0.33
    (ws["dir"] / "custom-config.json").write_text(json.dumps(custom_cfg), encoding="utf-8")

    outcome = run_verification(ws["config"], ws["out"])
    manifest = _recorded_manifest(outcome)
    assert manifest["parameters"]["robot_width"] == 0.52
    assert manifest["parameters"]["fall_height"] == 0.33
