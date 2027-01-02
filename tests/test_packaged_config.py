# SPDX-License-Identifier: Apache-2.0
"""Tests for resolving packaged:<robot>/<scenario> configs directly (#154)."""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import sys
import textwrap
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    ROBOT_MANIFEST_FORMAT,
    VerificationExecutionError,
    parse_packaged_config_ref,
    run_verification,
)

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

ROBOT_PROVIDER_MODULE = """
from livingproof_robot import RobotCapability, RobotObservation


class _PkgRobot:
    def capabilities(self):
        return [RobotCapability(name="locomotion", version="1.0")]

    def observe(self) -> RobotObservation:
        return RobotObservation(time_s=0.0, values={"tick": 1})

    def apply(self, command) -> None:
        return None


def make_robot():
    return _PkgRobot()
"""


def _cli_runner() -> CliRunner:
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


def _canonical_sha256(doc: dict[str, Any]) -> str:
    payload = json.dumps(
        doc,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _write_eval_descriptor(tmp_path: Path, monkeypatch, *, eval_id: str = "pkg-eval") -> Path:
    mods = tmp_path / "mods"
    mods.mkdir(parents=True, exist_ok=True)
    (mods / "pkg_eval_mod.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    current = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", f"{mods}:{current}" if current else str(mods))
    return _write_json(
        tmp_path / f"{eval_id}.json",
        {
            "id": eval_id,
            "grading": "robot",
            "entrypoint": {"module": "pkg_eval_mod"},
            "arguments": ["{evidence_manifest}", "--out", "{result}"],
            "exit_codes": {"0": "result"},
        },
    )


def _register_packaged_robot(
    tmp_path: Path,
    monkeypatch,
    *,
    ep_name: str = "bot",
    dist_name: str = "pkg-bot-adapter",
    version: str = "1.2.3",
    profile_id: str = "acme-bot",
    scenarios: dict[str, dict[str, Any]] | None = None,
    manifest_scenarios: list[str] | None = ("walk-hallway",),
    register_robot: bool = True,
    register_scenarios: bool = True,
    pkg_dir_name: str = "pkg_bot",
    raw_scenario_files: dict[str, str] | None = None,
) -> Path:
    """Install a synthetic robot + packaged scenario distribution on sys.path."""
    site = tmp_path / f"site-{dist_name}-{version}-{ep_name}"
    site.mkdir(parents=True, exist_ok=True)
    mod_dir = site / pkg_dir_name
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "provider.py").write_text(ROBOT_PROVIDER_MODULE, encoding="utf-8")
    (mod_dir / "scenarios.py").write_text(
        textwrap.dedent(
            """\
            from importlib import resources

            def scenario_configs_dir():
                return resources.files(__package__) / "_scenarios"
            """
        ),
        encoding="utf-8",
    )

    fixtures_dir = Path(__file__).parent / "fixtures" / "scenario"
    robot_profile = json.loads((fixtures_dir / "robot-profile.json").read_text(encoding="utf-8"))
    robot_profile["id"] = profile_id
    robot_profile["configurations"] = [{"name": "playground", "path": "config.json"}]
    configuration_profile = json.loads(
        (fixtures_dir / "configuration-profile.json").read_text(encoding="utf-8")
    )
    configuration_profile["robot"] = profile_id
    _write_json(mod_dir / "robot.json", robot_profile)
    _write_json(mod_dir / "config.json", configuration_profile)
    if manifest_scenarios is not None:
        _write_json(
            mod_dir / "manifest.json",
            {
                "format": ROBOT_MANIFEST_FORMAT,
                "scenarios": list(manifest_scenarios),
            },
        )

    scen_dir = mod_dir / "_scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    default_scenarios = {
        "walk-hallway": {
            "format": CONFIG_FORMAT,
            "trial": {
                "configuration": "playground",
                "scenario": "walk-hallway@0.3.0",
                "world": {"id": "hallway-open", "version": "0.9.0"},
            },
        }
    }
    for scen_id, payload in (scenarios if scenarios is not None else default_scenarios).items():
        _write_json(scen_dir / f"{scen_id}.json", payload)
    for filename, text in (raw_scenario_files or {}).items():
        (scen_dir / filename).write_text(text, encoding="utf-8")

    dist_info = site / f"{dist_name.replace('-', '_')}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {dist_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    ep_sections: list[str] = []
    if register_robot:
        ep_sections.append(
            f"[livingproof.robots]\n{ep_name} = {pkg_dir_name}.provider:make_robot\n"
        )
    if register_scenarios:
        ep_sections.append(
            f"[livingproof.robot_scenarios]\n"
            f"{ep_name} = {pkg_dir_name}.scenarios:scenario_configs_dir\n"
        )
    (dist_info / "entry_points.txt").write_text("\n".join(ep_sections), encoding="utf-8")
    record_lines = [
        f"{p.relative_to(site).as_posix()},," for p in sorted(site.rglob("*")) if p.is_file()
    ]
    (dist_info / "RECORD").write_text("\n".join(record_lines) + "\n", encoding="utf-8")

    for mod_name in list(sys.modules):
        if mod_name == pkg_dir_name or mod_name.startswith(f"{pkg_dir_name}."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
    importlib.invalidate_caches()
    monkeypatch.syspath_prepend(str(site))
    return site


def _register_evaluator_package(
    tmp_path: Path,
    monkeypatch,
    *,
    dist_name: str = "acme-eval-pkg",
    version: str = "3.4.5",
    eval_id: str = "acme-eval",
) -> None:
    site = tmp_path / f"site-{dist_name}-{version}"
    site.mkdir(parents=True, exist_ok=True)
    mod_name = dist_name.replace("-", "_")
    mod_dir = site / mod_name
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "main.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    _write_json(
        site / "livingproof-evaluator.json",
        {
            "id": eval_id,
            "package": {"name": dist_name},
            "grading": "robot",
            "entrypoint": {"module": f"{mod_name}.main"},
            "arguments": ["{evidence_manifest}", "--out", "{result}"],
            "exit_codes": {"0": "result"},
        },
    )
    dist_info = site / f"{mod_name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {dist_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    record_lines = [
        f"{p.relative_to(site).as_posix()},," for p in sorted(site.rglob("*")) if p.is_file()
    ]
    (dist_info / "RECORD").write_text("\n".join(record_lines) + "\n", encoding="utf-8")
    importlib.invalidate_caches()
    monkeypatch.syspath_prepend(str(site))
    existing_pp = str(site)
    current = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", f"{existing_pp}:{current}" if current else existing_pp)


def _register_second_sim(
    tmp_path: Path, monkeypatch, *, sim_name: str = "alt-sim", version: str = "0.9.0"
) -> None:
    site = tmp_path / f"site-sim-{sim_name}"
    site.mkdir(parents=True, exist_ok=True)
    mod_name = f"mod_{sim_name.replace('-', '_')}"
    (site / f"{mod_name}.py").write_text(
        textwrap.dedent(
            """\
            from livingproof_sim import SimulationObservation

            class _AltSim:
                def setup(self, config):
                    self.name = config["trial"]
                def run(self, trial):
                    return [SimulationObservation(step=0, time_s=0.0, values={})]
                def stop(self):
                    return None

            def make_sim():
                return _AltSim()
            """
        ),
        encoding="utf-8",
    )
    dist_info = site / f"{mod_name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {mod_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        f"[livingproof.sims]\n{sim_name} = {mod_name}:make_sim\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site))


def test_help_documents_packaged_config():
    result = _cli_runner().invoke(verify, ["run", "--help"])
    assert result.exit_code == 0
    assert "packaged:<robot>/<scenario>" in result.output
    assert "livingproof.robot_scenarios" in result.output


def test_missing_file_config_still_exits_2(tmp_path: Path):
    result = _cli_runner().invoke(
        verify,
        ["run", "--config", str(tmp_path / "missing.json"), "--output", str(tmp_path / "out")],
    )
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "bad_ref",
    [
        "packaged:",
        "packaged:bot",
        "packaged:bot/",
        "packaged:/walk-hallway",
        "packaged:bot/walk-hallway/extra",
        "packaged:../bot/walk-hallway",
        "packaged:Bot/walk-hallway",
        "packaged:bot/walk-hallway@0.3.0",
        "packaged:bot/walk hallway",
    ],
)
def test_malformed_packaged_refs_rejected(bad_ref: str, tmp_path: Path):
    with pytest.raises(VerificationExecutionError, match="packaged:<robot>/<scenario>"):
        parse_packaged_config_ref(bad_ref)
    result = _cli_runner().invoke(
        verify, ["run", "--config", bad_ref, "--output", str(tmp_path / "out")]
    )
    assert result.exit_code == 1
    assert not (tmp_path / "out").exists()


def test_packaged_config_cli_happy_path_and_provenance(tmp_path: Path, monkeypatch):
    _register_packaged_robot(tmp_path, monkeypatch)
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"
    mock_sim_ver = dist_version("livingproof-sim")

    result = _cli_runner().invoke(
        verify,
        [
            "run",
            "--config",
            "packaged:bot/walk-hallway",
            "--sim",
            "mock",
            "--evaluator",
            str(eval_path),
            "--output",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    run_dir = next((out / "runs").iterdir())
    verify_run(run_dir)
    assert_conforms(out)
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))

    expected_resolved = {
        "format": CONFIG_FORMAT,
        "trial": {
            "configuration": "playground",
            "scenario": "walk-hallway@0.3.0",
            "world": {"id": "hallway-open", "version": "0.9.0"},
            "robot": "bot@1.2.3",
            "sim": f"mock@{mock_sim_ver}",
        },
    }
    assert manifest["provenance"]["config_ref"] == "packaged:bot/walk-hallway"
    assert manifest["provenance"]["config_sha256"] == _canonical_sha256(expected_resolved)
    assert manifest["provenance"]["robot"]["name"] == "bot"
    assert manifest["provenance"]["robot"]["version"] == "1.2.3"
    assert manifest["provenance"]["simulator"]["name"] == "mock"
    assert manifest["provenance"]["simulator"]["version"] == mock_sim_ver
    assert manifest["trial"]["name"] == "walk-hallway-playground-bot-mock"


def test_packaged_config_accepts_profile_id_and_matching_robot_override(
    tmp_path: Path, monkeypatch
):
    _register_packaged_robot(tmp_path, monkeypatch)
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"

    outcome = run_verification(
        "packaged:acme-bot/walk-hallway",
        out,
        evaluators=[eval_path],
        robot="acme-bot",
        sim="mock",
    )
    manifest = outcome.result
    assert manifest["provenance"]["config_ref"] == "packaged:bot/walk-hallway"
    assert manifest["provenance"]["robot"]["name"] == "bot"
    assert manifest["provenance"]["robot"]["version"] == "1.2.3"


def test_packaged_config_via_envvar_without_sim(tmp_path: Path, monkeypatch):
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        scenarios={
            "custom-check": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "custom-no-sim"},
            }
        },
    )
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"
    monkeypatch.setenv("LIVINGPROOF_VERIFIER_CONFIG", "packaged:bot/custom-check")
    monkeypatch.setenv("LIVINGPROOF_VERIFIER_EVALUATOR", str(eval_path))

    result = _cli_runner().invoke(verify, ["run", "--output", str(out)])
    assert result.exit_code == 0, result.output
    run_dir = next((out / "runs").iterdir())
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert manifest["trial"]["name"] == "custom-no-sim"
    assert "simulator" not in manifest["provenance"]
    assert manifest["provenance"]["config_ref"] == "packaged:bot/custom-check"
    assert manifest["provenance"]["config_sha256"] == _canonical_sha256(
        {
            "format": CONFIG_FORMAT,
            "trial": {"name": "custom-no-sim", "robot": "bot@1.2.3"},
        }
    )


def test_packaged_config_fills_unversioned_evaluator_packages(tmp_path: Path, monkeypatch):
    _register_evaluator_package(tmp_path, monkeypatch, dist_name="acme-eval-pkg", version="3.4.5")
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        scenarios={
            "walk-hallway": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway@0.3.0",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                },
                "evaluators": ["acme-eval-pkg"],
            },
        },
    )
    out1 = tmp_path / "out1"
    outcome1 = run_verification("packaged:bot/walk-hallway", out1, sim="mock")
    assert outcome1.verdict == "PASS"
    assert outcome1.result["provenance"]["config_sha256"] == _canonical_sha256(
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "configuration": "playground",
                "scenario": "walk-hallway@0.3.0",
                "world": {"id": "hallway-open", "version": "0.9.0"},
                "robot": "bot@1.2.3",
                "sim": f"mock@{dist_version('livingproof-sim')}",
            },
            "evaluators": [{"package": "acme-eval-pkg", "version": "3.4.5"}],
        }
    )

    out2 = tmp_path / "out2"
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="bot2",
        dist_name="pkg-bot2-adapter",
        version="2.0.0",
        profile_id="acme-bot2",
        pkg_dir_name="pkg_bot2",
        scenarios={
            "walk-hallway": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway@0.3.0",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                },
                "evaluators": [{"package": "acme-eval-pkg", "id": "acme-eval"}],
            }
        },
    )
    outcome2 = run_verification("packaged:bot2/walk-hallway", out2, sim="mock")
    assert outcome2.verdict == "PASS"
    assert outcome2.result["provenance"]["config_sha256"] == _canonical_sha256(
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "configuration": "playground",
                "scenario": "walk-hallway@0.3.0",
                "world": {"id": "hallway-open", "version": "0.9.0"},
                "robot": "bot2@2.0.0",
                "sim": f"mock@{dist_version('livingproof-sim')}",
            },
            "evaluators": [{"package": "acme-eval-pkg", "id": "acme-eval", "version": "3.4.5"}],
        }
    )


def test_packaged_config_pinned_matching_and_unversioned_scenario(tmp_path: Path, monkeypatch):
    mock_sim_ver = dist_version("livingproof-sim")
    _register_evaluator_package(tmp_path, monkeypatch, dist_name="pin-eval-pkg", version="1.0.0")
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        scenarios={
            "walk-hallway": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                    "robot": "bot@1.2.3",
                    "sim": f"mock@{mock_sim_ver}",
                },
                "evaluators": [{"package": "pin-eval-pkg", "version": "1.0.0"}],
            }
        },
    )
    outcome = run_verification(
        "packaged:bot/walk-hallway",
        tmp_path / "out",
        scenario="walk-hallway@0.3.0",
    )
    assert outcome.verdict == "PASS"
    assert outcome.result["scenario"]["version"] == "0.3.0"


def test_packaged_config_unsupported_records_same_provenance(tmp_path: Path, monkeypatch):
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        manifest_scenarios=[],
        scenarios={
            "walk-hallway-backward-return": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway-backward-return@0.2.0",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                },
            }
        },
    )
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"
    outcome = run_verification(
        "packaged:bot/walk-hallway-backward-return",
        out,
        evaluators=[eval_path],
        sim="mock",
    )
    assert outcome.verdict == "UNSUPPORTED"
    assert outcome.result["provenance"]["config_ref"] == "packaged:bot/walk-hallway-backward-return"
    assert outcome.result["provenance"]["config_sha256"] == _canonical_sha256(
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "configuration": "playground",
                "scenario": "walk-hallway-backward-return@0.2.0",
                "world": {"id": "hallway-open", "version": "0.9.0"},
                "robot": "bot@1.2.3",
                "sim": f"mock@{dist_version('livingproof-sim')}",
            },
        }
    )


def test_packaged_config_errors_missing_and_invalid_entries(tmp_path: Path, monkeypatch):
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="no-scen",
        dist_name="no-scen-adapter",
        profile_id="no-scen-profile",
        pkg_dir_name="no_scen_pkg",
        register_scenarios=False,
    )
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="only-scen",
        dist_name="only-scen-adapter",
        profile_id="only-scen-profile",
        pkg_dir_name="only_scen_pkg",
        register_robot=False,
    )
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="bad-fmt",
        dist_name="bad-fmt-adapter",
        profile_id="bad-fmt-profile",
        pkg_dir_name="bad_fmt_pkg",
        scenarios={
            "walk-hallway": {
                "format": "livingproof-verifier-config/1.0.0",
                "trial": {"name": "legacy"},
            }
        },
    )
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="bad-json",
        dist_name="bad-json-adapter",
        profile_id="bad-json-profile",
        pkg_dir_name="bad_json_pkg",
        scenarios={},
        raw_scenario_files={"walk-hallway.json": "{not-json"},
    )
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"

    with pytest.raises(VerificationExecutionError, match="Unknown robot"):
        run_verification("packaged:missing-bot/walk-hallway", out, evaluators=[eval_path])
    with pytest.raises(VerificationExecutionError, match="livingproof.robot_scenarios"):
        run_verification("packaged:no-scen/walk-hallway", out, evaluators=[eval_path])
    with pytest.raises(VerificationExecutionError, match="livingproof.robots"):
        run_verification("packaged:only-scen/walk-hallway", out, evaluators=[eval_path])
    with pytest.raises(VerificationExecutionError, match="Unsupported configuration format"):
        run_verification("packaged:bad-fmt/walk-hallway", out, evaluators=[eval_path])
    with pytest.raises(VerificationExecutionError, match="Invalid JSON"):
        run_verification("packaged:bad-json/walk-hallway", out, evaluators=[eval_path])
    assert not out.exists()


def test_packaged_config_conflicts_and_missing_evaluators(tmp_path: Path, monkeypatch):
    _register_second_sim(tmp_path, monkeypatch, sim_name="alt-sim", version="0.9.0")
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="bot-a",
        dist_name="bot-a-adapter",
        version="1.2.3",
        profile_id="acme-bot-a",
        pkg_dir_name="bot_a_pkg",
        scenarios={
            "walk-hallway": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway@0.3.0",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                },
            },
            "pinned-conflict": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "name": "pinned-conflict",
                    "robot": "bot-a@9.9.9",
                },
            },
            "sim-pinned": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "name": "sim-pinned",
                    "sim": "alt-sim@0.9.0",
                },
            },
            "robot-other": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "name": "robot-other",
                    "robot": "bot-b@2.0.0",
                },
            },
            "uninstalled-eval": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "uninstalled-eval"},
                "evaluators": ["does-not-exist-eval-pkg"],
            },
            "relative-path": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "name": "relative-path",
                    "thresholds": "thresholds.json",
                },
            },
            "relative-eval": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "relative-eval"},
                "evaluators": [{"descriptor": "eval.json"}],
            },
            "relative-catalog": {
                "format": CONFIG_FORMAT,
                "catalog": {"scenarios": ["relative/scenarios"]},
                "trial": {"name": "relative-catalog"},
            },
            "relative-catalog-world": {
                "format": CONFIG_FORMAT,
                "catalog": {"worlds": ["relative/worlds"]},
                "trial": {"name": "relative-catalog-world"},
            },
        },
    )
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="bot-b",
        dist_name="bot-b-adapter",
        version="2.0.0",
        profile_id="acme-bot-b",
        pkg_dir_name="bot_b_pkg",
    )
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"

    # Missing evaluators
    with pytest.raises(VerificationExecutionError, match="omits 'evaluators'"):
        run_verification("packaged:bot-a/walk-hallway", out, sim="mock")
    # Version mismatch in trial.robot
    with pytest.raises(VerificationExecutionError, match="not 9.9.9"):
        run_verification("packaged:bot-a/pinned-conflict", out, evaluators=[eval_path])
    # Robot mismatch in trial.robot
    with pytest.raises(VerificationExecutionError, match="conflicts with robot"):
        run_verification("packaged:bot-a/robot-other", out, evaluators=[eval_path])
    # Conflicting --robot
    with pytest.raises(VerificationExecutionError, match="conflicts with --robot"):
        run_verification("packaged:bot-a/walk-hallway", out, robot="bot-b", evaluators=[eval_path])
    # Version mismatch in --robot
    with pytest.raises(VerificationExecutionError, match="not 0.0.1"):
        run_verification(
            "packaged:bot-a/walk-hallway", out, robot="bot-a@0.0.1", evaluators=[eval_path]
        )
    # Conflicting --sim vs trial.sim
    with pytest.raises(VerificationExecutionError, match="conflicts with --sim"):
        run_verification("packaged:bot-a/sim-pinned", out, sim="mock", evaluators=[eval_path])
    # Version mismatch in --sim
    with pytest.raises(VerificationExecutionError, match="not 9.9.9"):
        run_verification(
            "packaged:bot-a/walk-hallway", out, sim="alt-sim@9.9.9", evaluators=[eval_path]
        )
    # Conflicting --scenario
    with pytest.raises(VerificationExecutionError, match="conflicts with --scenario"):
        run_verification(
            "packaged:bot-a/walk-hallway",
            out,
            scenario="walk-hallway@0.1.0",
            evaluators=[eval_path],
        )
    with pytest.raises(VerificationExecutionError, match="conflicts with --scenario"):
        run_verification(
            "packaged:bot-a/walk-hallway",
            out,
            scenario="walk-corner-left@0.3.0",
            evaluators=[eval_path],
        )
    # Uninstalled evaluator package
    with pytest.raises(VerificationExecutionError, match="not installed"):
        run_verification("packaged:bot-a/uninstalled-eval", out)
    # Relative paths refused inside packaged configs
    with pytest.raises(VerificationExecutionError, match="absolute path"):
        run_verification("packaged:bot-a/relative-path", out, evaluators=[eval_path])
    with pytest.raises(VerificationExecutionError, match="absolute path"):
        run_verification("packaged:bot-a/relative-eval", out)
    with pytest.raises(
        VerificationExecutionError,
        match=r"catalog\.scenarios\[0\].*must be an absolute path.*no base directory",
    ):
        run_verification("packaged:bot-a/relative-catalog", out, evaluators=[eval_path])
    with pytest.raises(
        VerificationExecutionError,
        match=r"catalog\.worlds\[0\].*must be an absolute path.*no base directory",
    ):
        run_verification("packaged:bot-a/relative-catalog-world", out, evaluators=[eval_path])
    assert not out.exists()


def test_file_based_config_provenance_unchanged(tmp_path: Path, monkeypatch):
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    cfg_path = _write_json(
        tmp_path / "my-verifier.json",
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "name": "file-run",
                "robot": f"mock@{dist_version('livingproof-robot')}",
                "sim": f"mock@{dist_version('livingproof-sim')}",
            },
            "evaluators": [{"descriptor": str(eval_path)}],
        },
    )
    outcome = run_verification(cfg_path, tmp_path / "out")
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["config_ref"] == "my-verifier.json"
    assert (
        outcome.result["provenance"]["config_sha256"]
        == hashlib.sha256(cfg_path.read_bytes()).hexdigest()
    )


def test_packaged_config_ignores_whitespace_only_scenario_override(tmp_path: Path, monkeypatch):
    _register_packaged_robot(tmp_path, monkeypatch)
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    out = tmp_path / "out"
    monkeypatch.setenv("LIVINGPROOF_VERIFIER_SCENARIO", "   ")

    result = _cli_runner().invoke(
        verify,
        [
            "run",
            "--config",
            "packaged:bot/walk-hallway",
            "--sim",
            "mock",
            "--evaluator",
            str(eval_path),
            "--output",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    run_dir = next((out / "runs").iterdir())
    manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert manifest["scenario"]["id"] == "walk-hallway"
    assert manifest["scenario"]["version"] == "0.3.0"

    outcome = run_verification(
        "packaged:bot/walk-hallway",
        tmp_path / "out2",
        evaluators=[eval_path],
        sim="mock",
        scenario="   ",
    )
    assert outcome.verdict == "PASS"
    assert outcome.result["scenario"]["version"] == "0.3.0"


def test_packaged_config_legacy_robot_import_error(tmp_path: Path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "livingproof_robot" and "load_scenario_config" in (fromlist or ()):
            raise ImportError("cannot import name 'load_scenario_config'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(VerificationExecutionError, match="livingproof-robot' 4.1.1 or later"):
        run_verification("packaged:bot/walk-hallway", tmp_path / "out")

    # File-based configs remain completely unaffected when load_scenario_config is absent.
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)
    cfg_path = _write_json(
        tmp_path / "file.json",
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "name": "legacy-ok",
                "robot": f"mock@{dist_version('livingproof-robot')}",
                "sim": f"mock@{dist_version('livingproof-sim')}",
            },
            "evaluators": [{"descriptor": str(eval_path)}],
        },
    )
    outcome = run_verification(cfg_path, tmp_path / "out-file")
    assert outcome.verdict == "PASS"


def test_packaged_config_edge_cases_and_evaluator_override(tmp_path: Path, monkeypatch):
    _register_second_sim(tmp_path, monkeypatch, sim_name="alt-sim", version="0.9.0")
    _register_evaluator_package(tmp_path, monkeypatch, dist_name="edge-eval-pkg", version="1.5.0")
    _register_packaged_robot(
        tmp_path,
        monkeypatch,
        ep_name="edge-bot",
        dist_name="edge-bot-adapter",
        version="2.1.0",
        profile_id="edge-profile",
        pkg_dir_name="edge_bot_pkg",
        scenarios={
            "unversioned-refs": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "name": "unversioned-refs",
                    "robot": "edge-bot",
                    "sim": "alt-sim",
                },
                "evaluators": [{"package": "edge-eval-pkg"}],
            },
            "sim-mismatch": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "sim-mismatch", "sim": "alt-sim@9.9.9"},
                "evaluators": [{"package": "edge-eval-pkg"}],
            },
            "eval-mismatch": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "eval-mismatch"},
                "evaluators": [{"package": "edge-eval-pkg", "version": "9.9.9"}],
            },
            "eval-null-ver": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "eval-null-ver"},
                "evaluators": [{"package": "edge-eval-pkg", "version": None}],
            },
            "eval-empty": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "eval-empty"},
                "evaluators": [],
            },
            "eval-bad": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "eval-bad"},
                "evaluators": "bad",
            },
            "blank-robot": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "blank-robot", "robot": "   "},
            },
            "legacy-manifest-key": {
                "format": CONFIG_FORMAT,
                "trial": {"name": "legacy-key", "evidence_manifest": "m.json"},
                "evaluators": [{"package": "edge-eval-pkg"}],
            },
            "walk-hallway": {
                "format": CONFIG_FORMAT,
                "trial": {
                    "configuration": "playground",
                    "scenario": "walk-hallway@0.3.0",
                    "world": {"id": "hallway-open", "version": "0.9.0"},
                },
                "evaluators": ["does-not-exist-when-overridden"],
            },
        },
    )
    eval_path = _write_eval_descriptor(tmp_path, monkeypatch)

    # Unversioned robot, sim, and dict evaluator without id are all filled.
    outcome = run_verification("packaged:edge-bot/unversioned-refs", tmp_path / "out-ok")
    assert outcome.verdict == "PASS"
    assert outcome.result["provenance"]["config_sha256"] == _canonical_sha256(
        {
            "format": CONFIG_FORMAT,
            "trial": {
                "name": "unversioned-refs",
                "robot": "edge-bot@2.1.0",
                "sim": "alt-sim@0.9.0",
            },
            "evaluators": [{"package": "edge-eval-pkg", "version": "1.5.0"}],
        }
    )

    # --evaluator replaces declared evaluators even if the declared package is uninstalled.
    override_out = run_verification(
        "packaged:edge-bot/walk-hallway",
        tmp_path / "out-override",
        evaluators=[eval_path],
        sim="mock",
    )
    assert override_out.verdict == "PASS"

    out_err = tmp_path / "out-err"
    with pytest.raises(VerificationExecutionError, match="not 9.9.9"):
        run_verification("packaged:edge-bot/sim-mismatch", out_err)
    with pytest.raises(VerificationExecutionError, match="not 9.9.9"):
        run_verification("packaged:edge-bot/eval-mismatch", out_err)
    with pytest.raises(VerificationExecutionError, match="valid 'version' string"):
        run_verification("packaged:edge-bot/eval-null-ver", out_err)
    with pytest.raises(VerificationExecutionError, match="at least one evaluator"):
        run_verification("packaged:edge-bot/eval-empty", out_err)
    with pytest.raises(VerificationExecutionError, match="at least one evaluator"):
        run_verification("packaged:edge-bot/eval-bad", out_err)
    with pytest.raises(VerificationExecutionError, match="non-empty string"):
        run_verification("packaged:edge-bot/blank-robot", out_err)
    with pytest.raises(VerificationExecutionError, match="evidence_manifest"):
        run_verification("packaged:edge-bot/legacy-manifest-key", out_err)
    with pytest.raises(VerificationExecutionError, match="conflicts with --scenario"):
        run_verification(
            "packaged:edge-bot/walk-hallway",
            out_err,
            scenario="walk-hallway",
            evaluators=[eval_path],
        )
    for bad_scenario in ("walk-hallway@", "walk-hallway@0.3.0@extra"):
        with pytest.raises(VerificationExecutionError, match="<id> or <id>@<version>"):
            run_verification(
                "packaged:edge-bot/walk-hallway",
                out_err,
                scenario=bad_scenario,
                evaluators=[eval_path],
            )
    assert not out_err.exists()


def test_packaged_config_rejects_duplicate_robot_entry_points_before_factory(
    tmp_path: Path, monkeypatch
):
    marker = tmp_path / "factory-called"
    site = tmp_path / "dup-site"
    site.mkdir(parents=True, exist_ok=True)
    mod_dir = site / "dup_scen_mod"
    mod_dir.mkdir()
    (mod_dir / "__init__.py").write_text("", encoding="utf-8")
    (mod_dir / "scenarios.py").write_text(
        f"from pathlib import Path\n"
        f"def scenario_configs_dir():\n"
        f"    Path({str(marker)!r}).write_text('called')\n"
        f"    raise AssertionError('factory should not be called')\n",
        encoding="utf-8",
    )
    for idx in (1, 2):
        dist = site / f"dup_bot_{idx}-1.0.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text(
            f"Metadata-Version: 2.4\nName: dup-bot-{idx}\nVersion: 1.0.0\n",
            encoding="utf-8",
        )
        ep = "[livingproof.robots]\ndup-bot = dup_scen_mod:missing\n"
        if idx == 1:
            ep += "[livingproof.robot_scenarios]\ndup-bot = dup_scen_mod.scenarios:scenario_configs_dir\n"
        (dist / "entry_points.txt").write_text(ep, encoding="utf-8")
    importlib.invalidate_caches()
    monkeypatch.syspath_prepend(str(site))

    with pytest.raises(VerificationExecutionError, match="multiple distributions provide robot"):
        run_verification("packaged:dup-bot/walk-hallway", tmp_path / "out")
    assert not marker.exists()
