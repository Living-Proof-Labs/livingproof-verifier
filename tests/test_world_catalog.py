# SPDX-License-Identifier: Apache-2.0
"""Resolve trial.world by {id, version} from the installed livingproof-worlds catalog (#106)."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run
from livingproof_robot import FakeRobot
from livingproof_sim import EndTrial, FakeSimulator, SimulationObservation, validate_values

from livingproof_verifier import runner
from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    VerificationExecutionError,
    WorldDocumentError,
    run_verification,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIO_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "scenario"
HALLWAY_BYTES = (SCENARIO_FIXTURES / "hallway-open.json").read_bytes()
HALLWAY_DOC = json.loads(HALLWAY_BYTES)
HALLWAY_SHA256 = hashlib.sha256(HALLWAY_BYTES).hexdigest()
SUPPORTED_HALLWAY_BYTES = (SCENARIO_FIXTURES / "hallway-open-0.9.0.json").read_bytes()
SUPPORTED_HALLWAY_DOC = json.loads(SUPPORTED_HALLWAY_BYTES)
SUPPORTED_HALLWAY_SHA256 = hashlib.sha256(SUPPORTED_HALLWAY_BYTES).hexdigest()
ROBOT_PROFILE_BYTES = (SCENARIO_FIXTURES / "robot-profile.json").read_bytes()
CONFIG_PROFILE_BYTES = (SCENARIO_FIXTURES / "configuration-profile.json").read_bytes()

PASS_EVALUATOR = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
json.loads(args.manifest.read_text(encoding="utf-8"))
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
""".strip()


@pytest.fixture(autouse=True)
def _isolate_worlds_module(monkeypatch):
    monkeypatch.delitem(sys.modules, "livingproof_worlds", raising=False)
    importlib.invalidate_caches()
    yield
    sys.modules.pop("livingproof_worlds", None)
    importlib.invalidate_caches()


def _install_synthetic_worlds(
    tmp_path: Path,
    monkeypatch,
    entries: dict[tuple[str, str], Any],
    *,
    available: list[tuple[str, str]] | None = None,
    with_available_fn: bool = True,
    raise_on_call: Exception | None = None,
    extra_body: str = "",
) -> Path:
    """Install a synthetic ``livingproof_worlds`` package under ``tmp_path``."""
    pkg = tmp_path / f"worlds_pkg_{abs(hash(str(entries)))}"
    pkg.mkdir(parents=True, exist_ok=True)
    avail = sorted(entries) if available is None else available
    # Store bytes via base64/latin1-free repr so arbitrary invalid-UTF-8 bytes also work.
    lines = [
        "import base64",
        "class UnknownWorldError(LookupError):",
        "    def __init__(self, world_id, version, available=()):",
        "        self.world_id = world_id",
        "        self.version = version",
        "        self.available = tuple(available)",
        "        known = ', '.join(f'{w}@{v}' for w, v in available) or 'none'",
        "        super().__init__(f'Unknown world {world_id!r} version {version!r}. Available worlds: {known}.')",
        "_ENTRIES = {",
    ]
    for (wid, ver), val in entries.items():
        if isinstance(val, bytes):
            import base64

            b64 = base64.b64encode(val).decode("ascii")
            lines.append(f"    ({wid!r}, {ver!r}): base64.b64decode({b64!r}),")
        else:
            lines.append(f"    ({wid!r}, {ver!r}): {val!r},")
    lines.append("}")
    lines.append(f"_AVAILABLE = {avail!r}")
    if extra_body:
        lines.append(extra_body)
    elif raise_on_call is not None:
        lines.extend(
            [
                "def world_bytes(world_id, version):",
                f"    raise {type(raise_on_call).__name__}({str(raise_on_call)!r})",
            ]
        )
    else:
        lines.extend(
            [
                "def world_bytes(world_id, version):",
                "    if (world_id, version) not in _ENTRIES:",
                "        raise UnknownWorldError(world_id, version, _AVAILABLE)",
                "    return _ENTRIES[(world_id, version)]",
            ]
        )
    if with_available_fn:
        lines.extend(
            [
                "def available_worlds():",
                "    return list(_AVAILABLE)",
            ]
        )
    (pkg / "livingproof_worlds.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(pkg))
    monkeypatch.delitem(sys.modules, "livingproof_worlds", raising=False)
    importlib.invalidate_caches()
    return pkg


def _write_evaluator(work_dir: Path, monkeypatch) -> Path:
    mods = work_dir / "mods"
    mods.mkdir(parents=True, exist_ok=True)
    (mods / "world_cat_eval.py").write_text(PASS_EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    descriptor = work_dir / "eval.json"
    descriptor.write_text(
        json.dumps(
            {
                "id": "world-cat-eval",
                "grading": "robot",
                "entrypoint": {"module": "world_cat_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    return descriptor


def _write_config(
    work_dir: Path,
    descriptor: Path,
    trial: dict[str, Any],
    *,
    name: str = "config.json",
) -> Path:
    path = work_dir / name
    path.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": trial,
                "evaluators": [{"descriptor": str(descriptor)}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _one_run(out_dir: Path) -> tuple[Path, dict[str, Any]]:
    (run_json,) = out_dir.glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(out_dir)
    return run_json.parent, json.loads(run_json.read_text(encoding="utf-8"))


def _artifact_by_role(run_doc: dict[str, Any], role: str) -> dict[str, Any]:
    (entry,) = [item for item in run_doc["artifacts"] if item["role"] == role]
    return entry


def _manifest_for(run_dir: Path, run_doc: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    art = _artifact_by_role(run_doc, "evidence-manifest")
    manifest_path = run_dir / art["path"]
    return manifest_path, json.loads(manifest_path.read_text(encoding="utf-8"))


def _boundary_check_for(run_dir: Path, run_doc: dict[str, Any]) -> dict[str, Any]:
    art = _artifact_by_role(run_doc, "x-boundary-check")
    return json.loads((run_dir / art["path"]).read_text(encoding="utf-8"))


def _recorded_trial_for(run_dir: Path, run_doc: dict[str, Any]) -> dict[str, Any]:
    manifest_path, manifest = _manifest_for(run_dir, run_doc)
    return json.loads(
        (manifest_path.parent / manifest["trial"]["path"]).read_text(encoding="utf-8")
    )


def test_installed_world_matches_document_across_run_manifest_and_setup(tmp_path, monkeypatch):
    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): HALLWAY_BYTES})

    # Document run (local hallway-open.json)
    doc_dir = tmp_path / "doc_run"
    doc_dir.mkdir()
    (doc_dir / "hallway-open.json").write_bytes(HALLWAY_BYTES)
    doc_eval = _write_evaluator(doc_dir, monkeypatch)
    doc_cfg = _write_config(
        doc_dir,
        doc_eval,
        {
            "name": "hallway-check",
            "duration_s": 0.2,
            "world": {"document": "hallway-open.json"},
        },
    )

    orig_resolve_sim = runner._resolve_sim
    sims: list[FakeSimulator] = []

    def spy_sim(name: str):
        sim, info = orig_resolve_sim(name)
        sims.append(sim)
        return sim, info

    monkeypatch.setattr(runner, "_resolve_sim", spy_sim)

    doc_outcome = run_verification(doc_cfg, doc_dir / "out", robot="mock", sim="mock")
    doc_sim = sims[-1]
    doc_run_dir, doc_run = _one_run(doc_dir / "out")

    # Package run (id + version only, no document, no worlds_root)
    pkg_dir = tmp_path / "pkg_run"
    pkg_dir.mkdir()
    pkg_eval = _write_evaluator(pkg_dir, monkeypatch)
    pkg_cfg = _write_config(
        pkg_dir,
        pkg_eval,
        {
            "name": "hallway-check",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    pkg_outcome = run_verification(pkg_cfg, pkg_dir / "out", robot="mock", sim="mock")
    pkg_sim = sims[-1]
    pkg_run_dir, pkg_run = _one_run(pkg_dir / "out")

    assert pkg_outcome.verdict == doc_outcome.verdict == "PASS"
    assert (
        pkg_run["world"]
        == doc_run["world"]
        == {
            "id": "hallway-open",
            "version": "0.2.0",
            "sha256": HALLWAY_SHA256,
        }
    )
    assert (pkg_run_dir / "world/world.json").read_bytes() == HALLWAY_BYTES
    assert (pkg_run_dir / "world/world.json").read_bytes() == (
        doc_run_dir / "world/world.json"
    ).read_bytes()

    _, pkg_manifest = _manifest_for(pkg_run_dir, pkg_run)
    _, doc_manifest = _manifest_for(doc_run_dir, doc_run)
    assert pkg_manifest["trial"] == doc_manifest["trial"]
    assert pkg_manifest.get("world") == doc_manifest.get("world")

    pkg_world_art = _artifact_by_role(pkg_run, "x-world")
    assert pkg_world_art["path"] == "world/world.json"
    assert pkg_world_art["sha256"] == HALLWAY_SHA256

    assert doc_sim.setup_configs[0]["world"]["spec"] == HALLWAY_DOC
    assert doc_sim.setup_configs[0]["world"]["sha256"] == HALLWAY_SHA256
    assert pkg_sim.setup_configs[0]["world"] == {
        "id": "hallway-open",
        "version": "0.2.0",
        "spec": HALLWAY_DOC,
        "sha256": HALLWAY_SHA256,
    }
    assert _boundary_check_for(pkg_run_dir, pkg_run) == _boundary_check_for(doc_run_dir, doc_run)


def test_raw_bytes_and_sha256_preserved_without_reencoding(tmp_path, monkeypatch):
    modified_doc = copy.deepcopy(HALLWAY_DOC)
    modified_doc["title"] = "Compact formatting variant"
    raw_bytes = ("  " + json.dumps(modified_doc, separators=(",", ":")) + "\n\n").encode("utf-8")
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()
    assert (
        expected_sha
        != hashlib.sha256(json.dumps(modified_doc, indent=2).encode("utf-8")).hexdigest()
    )

    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): raw_bytes})
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "raw-bytes",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    sims: list[FakeSimulator] = []
    orig_resolve_sim = runner._resolve_sim
    monkeypatch.setattr(
        runner,
        "_resolve_sim",
        lambda name: (
            sims.append(orig_resolve_sim(name)[0]) or sims[-1],
            orig_resolve_sim(name)[1],
        ),
    )

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert (run_dir / "world/world.json").read_bytes() == raw_bytes
    assert run_doc["world"]["sha256"] == expected_sha
    assert _artifact_by_role(run_doc, "x-world")["sha256"] == expected_sha
    assert sims[0].setup_configs[0]["world"]["sha256"] == expected_sha


def test_closed_loop_boundary_check_runs_without_world_document(tmp_path, monkeypatch):
    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): HALLWAY_BYTES})
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "boundary-checked",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert _boundary_check_for(run_dir, run_doc) == {"status": "checked", "reason": None}


@pytest.mark.parametrize(
    ("step", "expected_end"),
    [
        ((1.0, 0.0), "mission-done"),
        ((0.0, 0.25), "left-world"),
    ],
)
def test_closed_loop_crossing_from_catalog_world_ends_trial(
    tmp_path, monkeypatch, step, expected_end
):
    _install_synthetic_worlds(
        tmp_path, monkeypatch, {("hallway-open", "0.9.0"): SUPPORTED_HALLWAY_BYTES}
    )
    work = tmp_path / f"work_{expected_end}"
    work.mkdir()
    (work / "robot-profile.json").write_bytes(ROBOT_PROFILE_BYTES)
    (work / "configuration-profile.json").write_bytes(CONFIG_PROFILE_BYTES)
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": f"walk-{expected_end}",
            "scenario": "walk-hallway@0.3.0",
            "world": {"id": "hallway-open", "version": "0.9.0"},
            "robot_profile": "robot-profile.json",
            "configuration_profile": "configuration-profile.json",
            "duration_s": 0.5,
        },
    )

    orig_resolve_sim = runner._resolve_sim
    dx, dy = step

    class _WalkerSim:
        def __init__(self, inner: FakeSimulator) -> None:
            self._inner = inner

        def setup(self, config: dict[str, Any]) -> None:
            self._inner.setup(config)

        def run(self, trial: dict[str, Any]) -> list[SimulationObservation]:
            return self._inner.run(trial)

        def run_with_robot(self, trial: dict[str, Any], robot) -> list[SimulationObservation]:
            model = robot.model().to_config()
            control_dt_s = float(model.get("control_dt_s") or 0.02)
            steps = int(trial.get("steps", 10))
            command = dict(trial.get("command") or {})
            observations = []
            for tick in range(steps + 1):
                values = {
                    "sensors": {name: [0.0] for name in model.get("sensors") or ()},
                    "joints": {
                        name: {"position": 0.0, "velocity": 0.0}
                        for name in model.get("actuators") or ()
                    },
                    "base_pose": {
                        "position": [tick * dx, tick * dy, 0.0],
                        "quaternion": [1.0, 0.0, 0.0, 0.0],
                    },
                    "contacts": [],
                    "actuator_targets": {},
                    "robot_model": dict(model),
                }
                validate_values(values)
                obs = SimulationObservation(
                    step=tick, time_s=round(tick * control_dt_s, 9), values=values
                )
                observations.append(obs)
                if tick == steps:
                    break
                try:
                    robot.control(copy.deepcopy(values), command)
                except EndTrial:
                    return observations
            return observations

        def stop(self) -> None:
            self._inner.stop()

    def resolve_walker(name: str):
        sim, info = orig_resolve_sim(name)
        return _WalkerSim(sim), info

    monkeypatch.setattr(runner, "_resolve_sim", resolve_walker)

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert _boundary_check_for(run_dir, run_doc) == {"status": "checked", "reason": None}
    assert _recorded_trial_for(run_dir, run_doc)["end"] == expected_end


def test_unbounded_catalog_world_stays_undeclared_no_boundaries(tmp_path, monkeypatch):
    unbounded = copy.deepcopy(HALLWAY_DOC)
    unbounded.pop("boundaries", None)
    unbounded_bytes = json.dumps(unbounded, indent=2).encode("utf-8")
    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): unbounded_bytes})

    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "unbounded-catalog",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "INCONCLUSIVE"
    run_dir, run_doc = _one_run(work / "out")
    assert _boundary_check_for(run_dir, run_doc) == {
        "status": "undeclared",
        "reason": "no-boundaries",
    }
    assert (run_dir / "world/world.json").read_bytes() == unbounded_bytes


@pytest.mark.parametrize("with_sim", [True, False])
def test_scenario_resolves_from_installed_world_without_document(tmp_path, monkeypatch, with_sim):
    _install_synthetic_worlds(
        tmp_path, monkeypatch, {("hallway-open", "0.9.0"): SUPPORTED_HALLWAY_BYTES}
    )
    work = tmp_path / f"work_{with_sim}"
    work.mkdir()
    (work / "robot-profile.json").write_bytes(ROBOT_PROFILE_BYTES)
    (work / "configuration-profile.json").write_bytes(CONFIG_PROFILE_BYTES)
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "hallway-scenario",
            "scenario": "walk-hallway@0.3.0",
            "world": {"id": "hallway-open", "version": "0.9.0"},
            "robot_profile": "robot-profile.json",
            "configuration_profile": "configuration-profile.json",
            "duration_s": 0.2,
        },
    )

    sims: list[FakeSimulator] = []
    if with_sim:
        orig_resolve_sim = runner._resolve_sim
        monkeypatch.setattr(
            runner,
            "_resolve_sim",
            lambda name: (
                sims.append(orig_resolve_sim(name)[0]) or sims[-1],
                orig_resolve_sim(name)[1],
            ),
        )

    outcome = run_verification(
        cfg,
        work / "out",
        robot="mock" if with_sim else None,
        sim="mock" if with_sim else None,
    )
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert run_doc["world"] == {
        "id": "hallway-open",
        "version": "0.9.0",
        "sha256": SUPPORTED_HALLWAY_SHA256,
    }
    assert (run_dir / "world/world.json").read_bytes() == SUPPORTED_HALLWAY_BYTES
    _, manifest = _manifest_for(run_dir, run_doc)
    assert manifest["world"] == {
        "id": "hallway-open",
        "version": "0.9.0",
        "sha256": SUPPORTED_HALLWAY_SHA256,
    }
    assert manifest["scenario"] == "walk-hallway@0.3.0"
    assert manifest["parameters"]["command_speed"] == 0.5
    assert manifest["parameters"]["time_limit"] == 27.0
    assert manifest["parameters"]["lateral_limit"] == 0.49
    assert manifest["parameters"]["exit_segment"] == 0.75
    assert manifest["parameters"]["fall_height"] == 0.5
    assert manifest["parameters"]["fits_width"] is True
    if with_sim:
        setup_cfg = sims[0].setup_configs[0]
        assert setup_cfg["world"] == {
            "id": "hallway-open",
            "version": "0.9.0",
            "spec": SUPPORTED_HALLWAY_DOC,
            "sha256": SUPPORTED_HALLWAY_SHA256,
        }
        assert setup_cfg["start"] == "spawn-entrance"


def test_explicit_document_takes_precedence_over_installed_world(tmp_path, monkeypatch):
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): HALLWAY_BYTES},
        raise_on_call=AssertionError("livingproof_worlds.world_bytes must not be called"),
    )
    work = tmp_path / "work"
    work.mkdir()
    local_doc = copy.deepcopy(HALLWAY_DOC)
    local_doc["title"] = "Explicit local world document"
    local_bytes = json.dumps(local_doc, indent=2).encode("utf-8")
    (work / "local-hallway.json").write_bytes(local_bytes)
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "explicit-doc-wins",
            "duration_s": 0.2,
            "world": {
                "document": "local-hallway.json",
                "id": "hallway-open",
                "version": "0.2.0",
            },
        },
    )

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert (run_dir / "world/world.json").read_bytes() == local_bytes
    assert run_doc["world"]["sha256"] == hashlib.sha256(local_bytes).hexdigest()


@pytest.mark.parametrize(
    ("world", "needle"),
    [
        ({"id": "no-such-world", "version": "0.2.0"}, "no-such-world"),
        ({"id": "hallway-open", "version": "9.9.9"}, "9.9.9"),
        ({"id": "../evil", "version": "0.2.0"}, "../evil"),
        ({"id": "hallway-open", "version": "../evil"}, "../evil"),
    ],
)
def test_unknown_world_or_traversal_fails_before_sim_or_robot_without_output(
    tmp_path, monkeypatch, world, needle
):
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): HALLWAY_BYTES, ("hallway-corner", "0.3.0"): HALLWAY_BYTES},
    )
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {"name": "unknown-world", "duration_s": 0.2, "world": world},
    )

    sim_calls: list[str] = []
    robot_calls: list[str] = []
    orig_sim = runner._resolve_sim

    class _SpySim:
        def __init__(self, inner):
            self._inner = inner

        def setup(self, config):
            sim_calls.append("setup")

        def run(self, trial):
            sim_calls.append("run")
            return []

        def run_with_robot(self, trial, robot):
            sim_calls.append("run_with_robot")
            return []

        def stop(self):
            sim_calls.append("stop")

    class _SpyRobot(FakeRobot):
        def capabilities(self):
            robot_calls.append("capabilities")
            return super().capabilities()

        def observe(self):
            robot_calls.append("observe")
            return super().observe()

        def model(self):
            robot_calls.append("model")
            return super().model()

        def control(self, sensors, command):
            robot_calls.append("control")
            return super().control(sensors, command)

    monkeypatch.setattr(
        runner, "_resolve_sim", lambda name: (_SpySim(orig_sim(name)[0]), orig_sim(name)[1])
    )
    monkeypatch.setattr(runner, "_resolve_robot", lambda name: _SpyRobot())

    out_dir = work / "out"
    result = CliRunner().invoke(
        verify,
        ["run", "--config", str(cfg), "--output", str(out_dir), "--sim", "mock", "--robot", "mock"],
    )
    assert result.exit_code == 1
    assert not out_dir.exists()
    assert sim_calls == []
    assert robot_calls == []
    assert needle in result.output
    assert "hallway-open@0.2.0" in result.output
    assert "hallway-corner@0.3.0" in result.output


@pytest.mark.parametrize(
    ("bad_bytes", "match"),
    [
        (b"\xff\xfe", "UTF-8"),
        (b"{not-json", "JSON"),
        (b"[1, 2, 3]", "JSON object"),
        (
            json.dumps({**HALLWAY_DOC, "id": "other-world"}).encode("utf-8"),
            "other-world",
        ),
        (
            json.dumps({**HALLWAY_DOC, "content_version": "9.9.9"}).encode("utf-8"),
            "9.9.9",
        ),
    ],
)
def test_corrupt_or_mismatched_catalog_bytes_fail_before_sim(
    tmp_path, monkeypatch, bad_bytes, match
):
    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): bad_bytes})
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "bad-catalog-bytes",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    sim_calls: list[str] = []
    orig_sim = runner._resolve_sim
    monkeypatch.setattr(
        runner,
        "_resolve_sim",
        lambda name: (
            type(
                "_NoRun",
                (),
                {
                    "setup": lambda self, c: sim_calls.append("setup"),
                    "run": lambda self, t: sim_calls.append("run"),
                    "run_with_robot": lambda self, t, r: sim_calls.append("run_with_robot"),
                    "stop": lambda self: sim_calls.append("stop"),
                },
            )(),
            orig_sim(name)[1],
        ),
    )

    out_dir = work / "out"
    with pytest.raises(VerificationExecutionError) as exc_info:
        run_verification(cfg, out_dir, robot="mock", sim="mock")
    assert "trial.world" in str(exc_info.value)
    assert match in str(exc_info.value)
    assert sim_calls == []
    assert not out_dir.exists()


@pytest.mark.parametrize("field", ["id", "content_version"])
@pytest.mark.parametrize("bad_value", [None, ""])
def test_catalog_world_missing_self_identity_raises_world_document_error(
    tmp_path, monkeypatch, field, bad_value
):
    doc = copy.deepcopy(HALLWAY_DOC)
    if bad_value is None:
        doc.pop(field, None)
    else:
        doc[field] = bad_value
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): json.dumps(doc).encode("utf-8")},
    )
    work = tmp_path / f"work_{field}_{bad_value}"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "missing-identity",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )
    out_dir = work / "out"
    with pytest.raises(WorldDocumentError) as exc_info:
        run_verification(cfg, out_dir, robot="mock", sim="mock")
    assert exc_info.value.key == "trial.world"
    assert exc_info.value.field == field
    assert not out_dir.exists()


@pytest.mark.parametrize(
    ("extra_body", "match"),
    [
        ("def world_bytes(world_id, version):\n    return 'not-bytes'", "instead of bytes"),
        (
            "def world_bytes(world_id, version):\n    raise OSError('disk read failed')",
            "disk read failed",
        ),
        ("NOT_WORLD_BYTES = True", "world_bytes"),
    ],
)
def test_broken_livingproof_worlds_package_fails_cleanly_before_sim(
    tmp_path, monkeypatch, extra_body, match
):
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): HALLWAY_BYTES},
        extra_body=extra_body,
    )
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "broken-pkg",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )
    out_dir = work / "out"
    with pytest.raises(VerificationExecutionError) as exc_info:
        run_verification(cfg, out_dir, robot="mock", sim="mock")
    assert match in str(exc_info.value)
    assert not out_dir.exists()


def test_internal_import_error_in_livingproof_worlds_does_not_fall_back(tmp_path, monkeypatch):
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): HALLWAY_BYTES},
        extra_body="import livingproof_missing_internal_dep",
    )
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "broken-internal-import",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )
    out_dir = work / "out"
    with pytest.raises(ModuleNotFoundError, match="livingproof_missing_internal_dep"):
        run_verification(cfg, out_dir, robot="mock", sim="mock")
    assert not out_dir.exists()


def test_worlds_root_and_network_are_ignored(tmp_path, monkeypatch):
    _install_synthetic_worlds(tmp_path, monkeypatch, {("hallway-open", "0.2.0"): HALLWAY_BYTES})
    work = tmp_path / "work"
    work.mkdir()
    poisoned_root = work / "poisoned_worlds" / "hallway-open" / "0.2.0"
    poisoned_root.mkdir(parents=True)
    poison_doc = copy.deepcopy(HALLWAY_DOC)
    poison_doc["title"] = "Poisoned worlds_root copy"
    (poisoned_root / "world.json").write_text(json.dumps(poison_doc), encoding="utf-8")

    def fail_network(*args, **kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(urllib.request, "urlopen", fail_network)

    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "ignore-worlds-root",
            "duration_s": 0.2,
            "worlds_root": str(work / "poisoned_worlds"),
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
    )

    outcome = run_verification(cfg, work / "out", robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run_doc = _one_run(work / "out")
    assert (run_dir / "world/world.json").read_bytes() == HALLWAY_BYTES
    assert run_doc["world"]["sha256"] == HALLWAY_SHA256


def test_missing_livingproof_worlds_fails_without_fallback(tmp_path, monkeypatch):
    import pytest

    from livingproof_verifier.runner import VerificationExecutionError

    monkeypatch.setitem(sys.modules, "livingproof_worlds", None)
    work = tmp_path / "work"
    work.mkdir()
    (work / "robot-profile.json").write_bytes(ROBOT_PROFILE_BYTES)
    (work / "configuration-profile.json").write_bytes(CONFIG_PROFILE_BYTES)
    desc = _write_evaluator(work, monkeypatch)

    sims: list[FakeSimulator] = []
    orig_sim = runner._resolve_sim
    monkeypatch.setattr(
        runner,
        "_resolve_sim",
        lambda name: (sims.append(orig_sim(name)[0]) or sims[-1], orig_sim(name)[1]),
    )

    plain_cfg = _write_config(
        work,
        desc,
        {
            "name": "absent-plain",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
        name="plain.json",
    )
    plain_out = work / "plain_out"
    with pytest.raises(VerificationExecutionError, match="livingproof-worlds"):
        run_verification(plain_cfg, plain_out, robot="mock", sim="mock")
    assert len(sims) == 1
    assert sims[0].setup_configs == []
    assert not plain_out.exists()

    plain_cli_out = work / "plain_cli_out"
    plain_result = CliRunner().invoke(
        verify,
        ["run", "--config", str(plain_cfg), "--output", str(plain_cli_out), "--sim", "mock"],
    )
    assert plain_result.exit_code == 1
    assert "livingproof-worlds" in plain_result.output
    assert not plain_cli_out.exists()

    scen_cfg = _write_config(
        work,
        desc,
        {
            "name": "absent-scenario",
            "scenario": "walk-hallway@0.3.0",
            "world": {"id": "hallway-open", "version": "0.9.0"},
            "robot_profile": "robot-profile.json",
            "configuration_profile": "configuration-profile.json",
        },
        name="scen.json",
    )
    scen_out = work / "scen_out"
    scen_result = CliRunner().invoke(
        verify, ["run", "--config", str(scen_cfg), "--output", str(scen_out)]
    )
    assert scen_result.exit_code == 1
    assert not scen_out.exists()
    assert "livingproof-worlds" in scen_result.output


def test_pyproject_and_uv_lock_require_livingproof_worlds_2_2_or_newer():
    import tomllib
    from pathlib import Path

    from packaging.requirements import Requirement
    from packaging.version import Version

    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = [Requirement(dep) for dep in pyproject["project"]["dependencies"]]
    world_reqs = [req for req in reqs if req.name == "livingproof-worlds"]
    assert len(world_reqs) == 1
    req = world_reqs[0]
    assert all(spec.operator != "==" for spec in req.specifier)
    assert Version("2.2.0") in req.specifier
    assert Version("2.1.0") not in req.specifier

    uv_lock = tomllib.loads((repo_root / "uv.lock").read_text(encoding="utf-8"))
    world_pkgs = [pkg for pkg in uv_lock["package"] if pkg["name"] == "livingproof-worlds"]
    assert len(world_pkgs) == 1
    assert Version(world_pkgs[0]["version"]) >= Version("2.2.0")


def test_real_installed_livingproof_worlds_resolves_hallway_open(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path

    import livingproof_worlds

    fixture_path = Path(__file__).resolve().parent / "fixtures" / "scenario" / "hallway-open.json"
    hallway_bytes = fixture_path.read_bytes()
    hallway_sha256 = hashlib.sha256(hallway_bytes).hexdigest()
    assert livingproof_worlds.world_bytes("hallway-open", "0.2.0") == hallway_bytes
    assert livingproof_worlds.world_sha256("hallway-open", "0.2.0") == hallway_sha256

    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    plain_cfg = _write_config(
        work,
        desc,
        {
            "name": "catalog-plain",
            "duration_s": 0.2,
            "world": {"id": "hallway-open", "version": "0.2.0"},
        },
        name="catalog-plain.json",
    )
    plain_out = work / "catalog_plain_out"
    outcome = run_verification(plain_cfg, plain_out, robot="mock", sim="mock")
    assert outcome.verdict == "PASS"
    run_dir, run = _one_run(plain_out)
    assert (run_dir / "world/world.json").read_bytes() == hallway_bytes
    assert run["world"]["sha256"] == hallway_sha256
    assert _boundary_check_for(run_dir, run) == {"status": "checked", "reason": None}

    unknown_cfg = _write_config(
        work,
        desc,
        {
            "name": "catalog-unknown",
            "duration_s": 0.2,
            "world": {"id": "no-such-world", "version": "0.2.0"},
        },
        name="catalog-unknown.json",
    )
    unknown_out = work / "catalog_unknown_out"
    result = CliRunner().invoke(
        verify,
        ["run", "--config", str(unknown_cfg), "--output", str(unknown_out), "--sim", "mock"],
    )
    assert result.exit_code == 1
    assert "unknown world" in result.output
    assert not unknown_out.exists()


def test_unknown_world_without_available_worlds_still_fails_cleanly(tmp_path, monkeypatch):
    _install_synthetic_worlds(
        tmp_path,
        monkeypatch,
        {("hallway-open", "0.2.0"): HALLWAY_BYTES},
        with_available_fn=False,
    )
    work = tmp_path / "work"
    work.mkdir()
    desc = _write_evaluator(work, monkeypatch)
    cfg = _write_config(
        work,
        desc,
        {
            "name": "unknown-no-list",
            "scenario": "walk-hallway@0.3.0",
            "robot_profile": str(SCENARIO_FIXTURES / "robot-profile.json"),
            "configuration_profile": str(SCENARIO_FIXTURES / "configuration-profile.json"),
            "world": {"id": "no-such-world", "version": "0.2.0"},
        },
    )
    out_dir = work / "out"
    result = CliRunner().invoke(verify, ["run", "--config", str(cfg), "--output", str(out_dir)])
    assert result.exit_code == 1
    assert not out_dir.exists()
    assert "no-such-world" in result.output


def test_cli_help_readme_and_docs_mention_installed_world_catalog():
    help_result = CliRunner().invoke(verify, ["run", "--help"])
    assert help_result.exit_code == 0, help_result.output
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    docs = (REPO_ROOT / "docs" / "index.md").read_text(encoding="utf-8")

    for text in (help_result.output, readme, docs):
        assert "livingproof-worlds" in text
        assert "document" in text
        assert "when livingproof-worlds is absent" not in text
        assert "does not fetch released world documents" not in text
