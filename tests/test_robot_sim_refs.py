# SPDX-License-Identifier: Apache-2.0
"""Tests for naming robot and simulator in config by id@version (#107)."""

from __future__ import annotations

import inspect
import json
import sys
import textwrap
from importlib.metadata import version as dist_version
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run
from livingproof_sim import describe_sim

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification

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


def _runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _setup_workspace(tmp_path: Path, monkeypatch, **trial_extra) -> dict[str, Path]:
    mods = tmp_path / "mods"
    mods.mkdir(parents=True, exist_ok=True)
    (mods / "ref_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))

    eval_path = tmp_path / "evaluator.json"
    eval_path.write_text(
        json.dumps(
            {
                "id": "ref-eval",
                "grading": "robot",
                "entrypoint": {"module": "ref_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "ref-trial", **trial_extra},
                "evaluators": [{"descriptor": str(eval_path)}],
            }
        ),
        encoding="utf-8",
    )
    return {"config": config_path, "out": tmp_path / "out", "mods": mods}


def _register_spy_providers(tmp_path: Path, monkeypatch) -> Path:
    plugin = tmp_path / "spy-providers"
    dist = plugin / "spy_providers-0.2.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: spy-providers\nVersion: 0.2.0\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        "[livingproof.robots]\nspy = spy_mod:make_robot\n"
        "[livingproof.sims]\nspy = spy_mod:make_sim\n",
        encoding="utf-8",
    )
    (plugin / "spy_mod.py").write_text(
        textwrap.dedent(
            """\
            from livingproof_robot import RobotCapability, RobotObservation
            from livingproof_sim import SimulationObservation

            class SpyRobot:
                def capabilities(self):
                    return [RobotCapability(name="spy", version="1.0")]
                def apply(self, inputs):
                    pass
                def observe(self):
                    return RobotObservation(time_s=0.0, values={"tick": 1})

            class SpySim:
                def setup(self, config):
                    pass
                def run(self, trial):
                    return [SimulationObservation(step=0, time_s=0.0, values={"ok": True})]
                def stop(self):
                    pass

            def make_robot():
                return SpyRobot()

            def make_sim():
                return SpySim()
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(plugin))
    sys.modules.pop("spy_mod", None)
    return plugin


def _register_fake_g1(
    root: Path,
    monkeypatch,
    *,
    dist_name: str = "livingproof-unitree-g1",
    pkg_dir: str = "lpl_g1",
    entry_name: str = "g1",
    profile_id: str | None = "unitree-g1",
    version: str = "5.0.1",
    editable: bool = False,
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

            class FakeG1:
                def capabilities(self):
                    return [RobotCapability(name="locomotion", version="1.0")]
                def apply(self, inputs):
                    pass
                def observe(self):
                    return RobotObservation(time_s=0.0, values={"tick": 1})

            def make_robot():
                return FakeG1()
            """
        ),
        encoding="utf-8",
    )
    if profile_id is not None:
        if editable:
            checkout = root / "editable-checkout"
            checkout.mkdir()
            (checkout / "robot.json").write_text(json.dumps({"id": profile_id}), encoding="utf-8")
            (dist_info / "direct_url.json").write_text(
                json.dumps({"url": checkout.resolve().as_uri(), "dir_info": {"editable": True}}),
                encoding="utf-8",
            )
        else:
            data_dir = mod_pkg / "_runtime_data"
            data_dir.mkdir()
            (data_dir / "robot.json").write_text(json.dumps({"id": profile_id}), encoding="utf-8")
            (dist_info / "RECORD").write_text(
                f"{pkg_dir}/_runtime_data/robot.json,,\n",
                encoding="utf-8",
            )
    monkeypatch.syspath_prepend(str(root))
    sys.modules.pop(pkg_dir, None)
    sys.modules.pop(f"{pkg_dir}.robot", None)
    return root


def test_minimal_mock_config_runs_without_flags_and_records_provenance(tmp_path, monkeypatch):
    robot_ver = dist_version("livingproof-robot")
    sim_ver = dist_version("livingproof-sim")
    ws = _setup_workspace(
        tmp_path,
        monkeypatch,
        robot=f"mock@{robot_ver}",
        sim=f"mock@{sim_ver}",
    )
    result = _runner().invoke(
        verify,
        ["run", "--config", str(ws["config"]), "--output", str(ws["out"])],
    )
    assert result.exit_code == 0, result.output + result.stderr
    (run_json,) = ws["out"].glob("runs/*/run.json")
    doc = json.loads(run_json.read_text(encoding="utf-8"))
    assert doc["verdict"] == "PASS"
    assert doc["provenance"]["robot"] == {"name": "mock"}
    info = describe_sim("mock")
    assert doc["provenance"]["simulator"] == {
        "name": "mock",
        "distribution": info.distribution,
        "version": sim_ver,
        "entry_point": info.entry_point,
    }
    assert sorted(a["path"] for a in doc["artifacts"] if a["role"] == "observation") == [
        "observation/observations.mcap",
        "observation/sim-observations.mcap",
    ]
    assert "world" not in doc
    verify_run(run_json.parent)
    assert_conforms(ws["out"])


def test_minimal_mock_config_closed_loop_runs_without_flags(tmp_path, monkeypatch):
    robot_ver = dist_version("livingproof-robot")
    sim_ver = dist_version("livingproof-sim")
    ws = _setup_workspace(
        tmp_path,
        monkeypatch,
        robot=f"mock@{robot_ver}",
        sim=f"mock@{sim_ver}",
        duration_s=0.1,
    )
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["robot"] == {"name": "mock"}
    assert outcome.result["provenance"]["simulator"]["name"] == "mock"
    trial_json = json.loads(
        (outcome.result_path.parent / "evidence-manifest/trials/ref-trial/trial.json").read_text(
            encoding="utf-8"
        )
    )
    assert trial_json["end"] == "time_limit"


@pytest.mark.parametrize(
    ("extra_args", "extra_env"),
    [
        (["--robot", "", "--sim", ""], None),
        ([], {"LIVINGPROOF_VERIFIER_ROBOT": "", "LIVINGPROOF_VERIFIER_SIM": ""}),
    ],
    ids=["empty-flags", "empty-env"],
)
def test_empty_overrides_leave_config_robot_and_sim_in_place(
    tmp_path, monkeypatch, extra_args, extra_env
):
    robot_ver = dist_version("livingproof-robot")
    sim_ver = dist_version("livingproof-sim")
    ws = _setup_workspace(
        tmp_path,
        monkeypatch,
        robot=f"mock@{robot_ver}",
        sim=f"mock@{sim_ver}",
    )
    result = _runner().invoke(
        verify,
        ["run", "--config", str(ws["config"]), "--output", str(ws["out"]), *extra_args],
        env=extra_env,
    )
    assert result.exit_code == 0, result.output + result.stderr
    (run_json,) = ws["out"].glob("runs/*/run.json")
    doc = json.loads(run_json.read_text(encoding="utf-8"))
    assert doc["provenance"]["robot"] == {"name": "mock"}
    assert doc["provenance"]["simulator"]["name"] == "mock"


def test_flags_and_env_override_config_robot_and_sim(tmp_path, monkeypatch):
    _register_spy_providers(tmp_path, monkeypatch)
    ws = _setup_workspace(
        tmp_path,
        monkeypatch,
        robot="mock@0.0.0",
        sim="mock@0.0.0",
    )
    env_out = tmp_path / "env-out"
    res_env = _runner().invoke(
        verify,
        ["run", "--config", str(ws["config"]), "--output", str(env_out)],
        env={"LIVINGPROOF_VERIFIER_ROBOT": "spy", "LIVINGPROOF_VERIFIER_SIM": "spy"},
    )
    assert res_env.exit_code == 0, res_env.output + res_env.stderr
    (env_run,) = env_out.glob("runs/*/run.json")
    env_doc = json.loads(env_run.read_text(encoding="utf-8"))
    assert env_doc["provenance"]["robot"] == {"name": "spy"}
    assert env_doc["provenance"]["simulator"]["name"] == "spy"

    flag_out = tmp_path / "flag-out"
    res_flag = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(flag_out),
            "--robot",
            "mock",
            "--sim",
            "mock",
        ],
        env={"LIVINGPROOF_VERIFIER_ROBOT": "spy", "LIVINGPROOF_VERIFIER_SIM": "spy"},
    )
    assert res_flag.exit_code == 0, res_flag.output + res_flag.stderr
    (flag_run,) = flag_out.glob("runs/*/run.json")
    flag_doc = json.loads(flag_run.read_text(encoding="utf-8"))
    assert flag_doc["provenance"]["robot"] == {"name": "mock"}
    assert flag_doc["provenance"]["simulator"]["name"] == "mock"


def test_config_version_mismatch_fails_with_exit_1_and_writes_nothing(tmp_path, monkeypatch):
    robot_ver = dist_version("livingproof-robot")
    sim_ver = dist_version("livingproof-sim")

    ws_robot = _setup_workspace(
        tmp_path / "bad-robot",
        monkeypatch,
        robot="mock@99.0.0",
        sim=f"mock@{sim_ver}",
    )
    res_robot = _runner().invoke(
        verify, ["run", "--config", str(ws_robot["config"]), "--output", str(ws_robot["out"])]
    )
    assert res_robot.exit_code == 1
    assert f"installed at version {robot_ver}, not 99.0.0" in res_robot.stderr
    assert not ws_robot["out"].exists()

    ws_sim = _setup_workspace(
        tmp_path / "bad-sim",
        monkeypatch,
        robot=f"mock@{robot_ver}",
        sim="mock@99.0.0",
    )
    res_sim = _runner().invoke(
        verify, ["run", "--config", str(ws_sim["config"]), "--output", str(ws_sim["out"])]
    )
    assert res_sim.exit_code == 1
    assert f"installed at version {sim_ver}, not 99.0.0" in res_sim.stderr
    assert not ws_sim["out"].exists()


def test_cli_override_with_id_at_version_checks_version(tmp_path, monkeypatch):
    robot_ver = dist_version("livingproof-robot")
    sim_ver = dist_version("livingproof-sim")
    ws = _setup_workspace(tmp_path, monkeypatch)

    ok = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(ws["out"]),
            "--robot",
            f"mock@{robot_ver}",
            "--sim",
            f"mock@{sim_ver}",
        ],
    )
    assert ok.exit_code == 0, ok.output + ok.stderr

    bad = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(tmp_path / "bad-out"),
            "--robot",
            "mock@0.0.0",
        ],
    )
    assert bad.exit_code == 1
    assert "not 0.0.0" in bad.stderr
    assert not (tmp_path / "bad-out").exists()


@pytest.mark.parametrize("field", ["robot", "sim"])
@pytest.mark.parametrize("bad_value", ["mock", "", "mock@", "@1.0.0", "../mock@1.0.0", "a@1@2"])
def test_config_requires_id_at_version_format(tmp_path, monkeypatch, field, bad_value):
    ws = _setup_workspace(tmp_path, monkeypatch, **{field: bad_value})
    with pytest.raises(VerificationExecutionError, match="<id>@<version>"):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()


@pytest.mark.parametrize("field", ["robot", "sim"])
def test_config_rejects_non_string_robot_or_sim(tmp_path, monkeypatch, field):
    ws = _setup_workspace(tmp_path, monkeypatch, **{field: 7})
    with pytest.raises(VerificationExecutionError, match=f"'trial.{field}' must be a string"):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()


@pytest.mark.parametrize("field", ["robot", "sim"])
def test_config_null_robot_or_sim_is_unset(tmp_path, monkeypatch, field):
    ws = _setup_workspace(tmp_path, monkeypatch, **{field: None})
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.verdict == "PASS"
    assert field not in outcome.result["provenance"]
    if field == "sim":
        assert "simulator" not in outcome.result["provenance"]


@pytest.mark.parametrize("editable", [False, True], ids=["wheel-record", "editable-direct-url"])
def test_robot_profile_id_resolves_to_entry_point_and_checks_version(
    tmp_path, monkeypatch, editable
):
    _register_fake_g1(tmp_path / "g1-pkg", monkeypatch, version="5.0.1", editable=editable)
    ws = _setup_workspace(tmp_path, monkeypatch, robot="unitree-g1@5.0.1")
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["robot"] == {"name": "g1"}

    monkeypatch.setenv("FAIL_ON_IMPORT", "1")
    bad_ws = _setup_workspace(tmp_path / "mismatch", monkeypatch, robot="unitree-g1@5.0.0")
    with pytest.raises(
        VerificationExecutionError,
        match=r"Robot 'unitree-g1' \(livingproof-unitree-g1\) is installed at version 5\.0\.1, not 5\.0\.0",
    ):
        run_verification(bad_ws["config"], bad_ws["out"])
    assert not bad_ws["out"].exists()


def test_unknown_provider_in_config_fails_with_exit_1(tmp_path, monkeypatch):
    ws = _setup_workspace(tmp_path, monkeypatch, robot="nope@1.0.0")
    res = _runner().invoke(
        verify, ["run", "--config", str(ws["config"]), "--output", str(ws["out"])]
    )
    assert res.exit_code == 1
    assert "Unknown robot 'nope'" in res.stderr
    assert not ws["out"].exists()

    ws_sim = _setup_workspace(tmp_path / "sim", monkeypatch, sim="nope@1.0.0")
    res_sim = _runner().invoke(
        verify, ["run", "--config", str(ws_sim["config"]), "--output", str(ws_sim["out"])]
    )
    assert res_sim.exit_code == 1
    assert "Unknown simulator 'nope'" in res_sim.stderr
    assert not ws_sim["out"].exists()


def test_robot_dist_fallback_and_robot_exclusion(tmp_path, monkeypatch):
    pkg = tmp_path / "g1-no-json"
    dist = pkg / "livingproof_unitree_g1-5.0.2.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: livingproof-unitree-g1\nVersion: 5.0.2\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        "[livingproof.robots]\ng1 = lpl_fake_fallback:make_robot\n",
        encoding="utf-8",
    )
    (pkg / "lpl_fake_fallback.py").write_text(
        textwrap.dedent(
            """\
            from livingproof_robot import RobotCapability, RobotObservation

            class FallbackRobot:
                def capabilities(self):
                    return [RobotCapability(name="g1", version="1.0")]
                def apply(self, inputs):
                    pass
                def observe(self):
                    return RobotObservation(time_s=0.0, values={})

            def make_robot():
                return FallbackRobot()
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(pkg))

    ws = _setup_workspace(tmp_path / "ok", monkeypatch, robot="unitree-g1@5.0.2")
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["robot"] == {"name": "g1"}

    # "robot" must not fall back to the core "livingproof-robot" contract distribution.
    core_ws = _setup_workspace(tmp_path / "core", monkeypatch, robot="robot@1.0.0")
    with pytest.raises(VerificationExecutionError, match="Unknown robot 'robot'"):
        run_verification(core_ws["config"], core_ws["out"])


def test_duplicate_robot_profile_id_fails_with_ambiguity(tmp_path, monkeypatch):
    _register_fake_g1(tmp_path / "g1-a", monkeypatch, version="5.0.1")
    pkg_b = tmp_path / "g1-b"
    dist_b = pkg_b / "other_unitree_g1-5.0.1.dist-info"
    dist_b.mkdir(parents=True)
    (dist_b / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: other-unitree-g1\nVersion: 5.0.1\n",
        encoding="utf-8",
    )
    (dist_b / "entry_points.txt").write_text(
        "[livingproof.robots]\ng1-alt = lpl_g1_alt:make_robot\n",
        encoding="utf-8",
    )
    data_dir = pkg_b / "other_unitree_g1-5.0.1.data" / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "robot.json").write_text(json.dumps({"id": "unitree-g1"}), encoding="utf-8")
    (dist_b / "RECORD").write_text(
        "other_unitree_g1-5.0.1.data/data/robot.json,sha256=dummy,1\n",
        encoding="utf-8",
    )
    (pkg_b / "lpl_g1_alt.py").write_text("def make_robot():\n    raise AssertionError\n")
    monkeypatch.syspath_prepend(str(pkg_b))
    monkeypatch.setenv("FAIL_ON_IMPORT", "1")

    ws = _setup_workspace(tmp_path / "dup", monkeypatch, robot="unitree-g1@5.0.1")
    with pytest.raises(VerificationExecutionError, match="multiple distributions provide robot"):
        run_verification(ws["config"], ws["out"])
    assert not ws["out"].exists()


def test_cli_sim_mismatch_bare_profile_and_empty_flag_env_fallback(tmp_path, monkeypatch):
    _register_spy_providers(tmp_path / "spy", monkeypatch)
    _register_fake_g1(tmp_path / "g1-pkg", monkeypatch, version="5.0.1")

    ws = _setup_workspace(tmp_path / "ws", monkeypatch)
    bad_sim = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(tmp_path / "bad-sim-out"),
            "--sim",
            "mock@0.0.0",
        ],
    )
    assert bad_sim.exit_code == 1
    assert "not 0.0.0" in bad_sim.stderr
    assert not (tmp_path / "bad-sim-out").exists()

    bare_g1_out = tmp_path / "g1-out"
    bare_g1 = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(bare_g1_out),
            "--robot",
            "unitree-g1",
        ],
    )
    assert bare_g1.exit_code == 0, bare_g1.output + bare_g1.stderr
    (g1_run,) = bare_g1_out.glob("runs/*/run.json")
    assert json.loads(g1_run.read_text(encoding="utf-8"))["provenance"]["robot"] == {"name": "g1"}

    fallback_out = tmp_path / "fallback-out"
    fallback = _runner().invoke(
        verify,
        [
            "run",
            "--config",
            str(ws["config"]),
            "--output",
            str(fallback_out),
            "--robot",
            "",
        ],
        env={"LIVINGPROOF_VERIFIER_ROBOT": "spy"},
    )
    assert fallback.exit_code == 0, fallback.output + fallback.stderr
    (spy_run,) = fallback_out.glob("runs/*/run.json")
    assert json.loads(spy_run.read_text(encoding="utf-8"))["provenance"]["robot"] == {"name": "spy"}
