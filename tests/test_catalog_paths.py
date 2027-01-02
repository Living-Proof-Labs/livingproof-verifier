# SPDX-License-Identifier: Apache-2.0
"""Scenario specs and worlds load from extra catalog paths beside the built-in catalog (#176, #200)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import socket
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest

from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification
from test_scenario import FIXTURES, _install_spy

BUILTIN = "walk-hallway@0.3.0"


def _builtin_spec() -> bytes:
    return (
        files("livingproof_scenario_parameters")
        .joinpath("scenarios", "walk-hallway", "parameters.json")
        .read_bytes()
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    _install_spy(tmp_path, monkeypatch)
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
    return {"dir": folder, "out": tmp_path / "out", "root": tmp_path}


def _private_scenario(root: Path, scenario_id: str, world_id: str = "hallway-open") -> Path:
    """A customer scenario directory laid out as <id>/parameters.json, copied as plain files."""
    spec = json.loads(_builtin_spec())
    spec["scenario"] = {"id": scenario_id, "revision": "0.2.0"}
    spec["world"]["id"] = world_id
    if world_id != "hallway-open":
        spec["world"]["content_version"] = "0.2.0"
    folder = root / scenario_id
    folder.mkdir(parents=True)
    (folder / "parameters.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")
    return folder


def _private_world(root: Path, world_id: str, version: str = "0.2.0") -> Path:
    doc = json.loads((FIXTURES / "scenario" / "hallway-open.json").read_text(encoding="utf-8"))
    doc["id"] = world_id
    doc["content_version"] = version
    folder = root / world_id / version
    folder.mkdir(parents=True)
    (folder / "world.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return folder


def _config(workspace, catalog=None, **trial) -> Path:
    base = {
        "world": {"document": "hallway-open.json"},
        "robot_profile": "robot-profile.json",
        "configuration_profile": "configuration-profile.json",
    }
    doc = {
        "format": CONFIG_FORMAT,
        "trial": {**base, **trial},
        "evaluators": [{"descriptor": "eval.json"}],
    }
    if catalog is not None:
        doc["catalog"] = catalog
    path = workspace["dir"] / "config.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _run(workspace, scenario, catalog=None, **trial):
    return run_verification(
        _config(workspace, catalog, **trial),
        workspace["out"],
        robot="mock",
        sim="spy",
        scenario=scenario,
    )


def _run_dir(outcome) -> Path:
    return outcome.result_path.parent


def test_default_configuration_uses_the_built_in_catalog(workspace):
    outcome = _run(workspace, BUILTIN)
    run_dir = _run_dir(outcome)
    recorded = (run_dir / "scenario" / "parameters.json").read_bytes()
    assert recorded == _builtin_spec()
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_doc["scenario"]["sha256"] == hashlib.sha256(_builtin_spec()).hexdigest()


def test_private_scenario_and_private_world_load_from_absolute_paths(workspace):
    scenarios = workspace["root"] / "customer" / "scenarios"
    worlds = workspace["root"] / "customer" / "worlds"
    folder = _private_scenario(scenarios, "accessible-doorway-ada", "customer-hallway")
    _private_world(worlds, "customer-hallway")
    outcome = _run(
        workspace,
        "accessible-doorway-ada@0.2.0",
        {"scenarios": [str(scenarios)], "worlds": [str(worlds)]},
        world={"id": "customer-hallway", "version": "0.2.0"},
    )
    run_dir = _run_dir(outcome)
    spec = (folder / "parameters.json").read_bytes()
    world = (worlds / "customer-hallway" / "0.2.0" / "world.json").read_bytes()
    assert (run_dir / "scenario" / "parameters.json").read_bytes() == spec
    assert (run_dir / "world" / "world.json").read_bytes() == world
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_doc["scenario"]["id"] == "accessible-doorway-ada"
    assert run_doc["scenario"]["sha256"] == hashlib.sha256(spec).hexdigest()
    assert run_doc["world"]["id"] == "customer-hallway"
    assert run_doc["world"]["sha256"] == hashlib.sha256(world).hexdigest()


def test_private_scenario_can_use_a_built_in_world_and_built_in_scenarios_still_load(workspace):
    scenarios = workspace["root"] / "customer-scenarios"
    _private_scenario(scenarios, "accessible-doorway-ada")
    catalog = {"scenarios": [str(scenarios / "accessible-doorway-ada" / "parameters.json")]}
    outcome = _run(workspace, "accessible-doorway-ada@0.2.0", catalog)
    assert json.loads((_run_dir(outcome) / "run.json").read_text())["scenario"]["id"] == (
        "accessible-doorway-ada"
    )
    workspace["out"] = workspace["root"] / "out-builtin"
    outcome = _run(workspace, BUILTIN, catalog)
    assert (_run_dir(outcome) / "scenario" / "parameters.json").read_bytes() == _builtin_spec()


def test_several_scenario_files_in_one_directory_and_namespaced_layout(workspace):
    root = workspace["root"] / "delivered"
    _private_scenario(root / "anybotics", "accessible-doorway-ada")
    _private_scenario(root / "anybotics", "accessible-ramp-ada")
    catalog = {"scenarios": [str(root)]}
    for scenario_id in ("accessible-doorway-ada", "accessible-ramp-ada"):
        workspace["out"] = workspace["root"] / f"out-{scenario_id}"
        outcome = _run(workspace, f"{scenario_id}@0.2.0", catalog)
        assert json.loads((_run_dir(outcome) / "run.json").read_text())["scenario"]["id"] == (
            scenario_id
        )


def test_relative_catalog_paths_resolve_against_config_dir_not_cwd(workspace, monkeypatch):
    # Place private catalog beside config.json and a parent-relative sibling above it.
    scenarios = workspace["dir"] / "catalog" / "private-hallway"
    folder = _private_scenario(scenarios, "accessible-doorway-ada", "customer-hallway")
    desc_bytes = json.dumps(
        {
            "scenario": {"id": "accessible-doorway-ada", "revision": "0.2.0"},
            "world": {"id": "customer-hallway", "content_version": "0.2.0"},
            "mission": {"title": "Relative scenario", "description": "Loaded relative to config."},
        }
    ).encode("utf-8")
    (folder / "description.json").write_bytes(desc_bytes)
    worlds = workspace["root"] / "shared-worlds"
    _private_world(worlds, "customer-hallway")

    # Place cwd one level deeper so ../shared-worlds does not alias the real worlds dir;
    # resolving either scenarios or worlds against cwd would load the wrong files.
    decoy_cwd = workspace["root"] / "other" / "cwd"
    decoy_folder = _private_scenario(
        decoy_cwd / "catalog" / "private-hallway", "accessible-doorway-ada", "customer-hallway"
    )
    decoy_spec = json.loads((decoy_folder / "parameters.json").read_text(encoding="utf-8"))
    decoy_spec["parameters"]["command_speed"]["value"] = 0.9
    (decoy_folder / "parameters.json").write_text(json.dumps(decoy_spec), encoding="utf-8")
    decoy_worlds = workspace["root"] / "other" / "shared-worlds"
    decoy_world_dir = _private_world(decoy_worlds, "customer-hallway")
    decoy_world = json.loads((decoy_world_dir / "world.json").read_text(encoding="utf-8"))
    decoy_world["$comment"] = "decoy"
    (decoy_world_dir / "world.json").write_text(json.dumps(decoy_world), encoding="utf-8")
    monkeypatch.chdir(decoy_cwd)

    outcome = _run(
        workspace,
        "accessible-doorway-ada@0.2.0",
        {
            "scenarios": ["catalog/private-hallway/accessible-doorway-ada/parameters.json"],
            "worlds": ["../shared-worlds"],
        },
        world={"id": "customer-hallway", "version": "0.2.0"},
    )
    run_dir = _run_dir(outcome)
    spec = (folder / "parameters.json").read_bytes()
    world = (worlds / "customer-hallway" / "0.2.0" / "world.json").read_bytes()
    assert (run_dir / "scenario" / "parameters.json").read_bytes() == spec
    assert (run_dir / "scenario" / "description.json").read_bytes() == desc_bytes
    assert (run_dir / "world" / "world.json").read_bytes() == world
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_doc["scenario"]["id"] == "accessible-doorway-ada"
    assert run_doc["scenario"]["sha256"] == hashlib.sha256(spec).hexdigest()
    assert run_doc["world"]["id"] == "customer-hallway"
    assert run_doc["world"]["sha256"] == hashlib.sha256(world).hexdigest()


def test_relative_catalog_override_object_replaces_builtin(workspace):
    scenarios = workspace["dir"] / "overrides"
    folder = scenarios / "walk-hallway"
    folder.mkdir(parents=True)
    spec = json.loads(_builtin_spec())
    spec["parameters"]["command_speed"]["value"] = 0.3
    (folder / "parameters.json").write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="repeats a built-in scenario"):
        _run(workspace, BUILTIN, {"scenarios": ["overrides"]})
    outcome = _run(workspace, BUILTIN, {"scenarios": [{"path": "overrides", "override": True}]})
    recorded = (_run_dir(outcome) / "scenario" / "parameters.json").read_bytes()
    assert recorded == (folder / "parameters.json").read_bytes()
    assert recorded != _builtin_spec()


def test_relative_and_absolute_paths_defining_same_scenario_are_refused(workspace):
    scenarios = workspace["dir"] / "customer"
    _private_scenario(scenarios, "accessible-doorway-ada")
    with pytest.raises(VerificationExecutionError, match="two extra catalog paths"):
        _run(
            workspace,
            "accessible-doorway-ada@0.2.0",
            {"scenarios": ["customer", str(scenarios)]},
        )


def test_relative_world_override_object_replaces_builtin(workspace):
    from livingproof_worlds import available_worlds, world_bytes

    target = next(
        (
            entry if isinstance(entry, tuple) else (entry["id"], entry["version"])
            for entry in available_worlds()
        ),
        None,
    )
    assert target is not None
    worlds = workspace["dir"] / "world-overrides"
    folder = worlds / target[0] / target[1]
    folder.mkdir(parents=True)
    doc = json.loads(world_bytes(*target).decode("utf-8"))
    doc["$comment"] = "overridden"
    override_bytes = json.dumps(doc).encode("utf-8")
    (folder / "world.json").write_bytes(override_bytes)
    with pytest.raises(VerificationExecutionError, match="repeats a built-in world"):
        _run(
            workspace,
            None,
            {"worlds": ["world-overrides"]},
            world={"id": target[0], "version": target[1]},
        )
    outcome = _run(
        workspace,
        None,
        {"worlds": [{"path": "world-overrides", "override": True}]},
        name="world-override-trial",
        world={"id": target[0], "version": target[1]},
    )
    run_dir = _run_dir(outcome)
    recorded = (run_dir / "world" / "world.json").read_bytes()
    assert recorded == override_bytes
    assert recorded != world_bytes(*target)
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert run_doc["world"]["id"] == target[0]
    assert run_doc["world"]["version"] == target[1]
    assert run_doc["world"]["sha256"] == hashlib.sha256(override_bytes).hexdigest()


def test_relative_and_absolute_paths_defining_same_world_are_refused(workspace):
    worlds = workspace["dir"] / "customer-worlds"
    _private_world(worlds, "customer-hallway")
    with pytest.raises(VerificationExecutionError, match="two extra catalog paths"):
        _run(
            workspace,
            None,
            {"worlds": ["customer-worlds", str(worlds)]},
            world={"id": "customer-hallway", "version": "0.2.0"},
        )


@pytest.mark.parametrize("kind", ["scenarios", "worlds"])
def test_relative_catalog_path_without_base_dir_is_refused(kind):
    from livingproof_verifier.catalog import CatalogError, load_catalog

    with pytest.raises(CatalogError, match="must be an absolute path"):
        load_catalog({kind: ["relative/catalog"]})
    with pytest.raises(CatalogError, match="must be an absolute path"):
        load_catalog({kind: [{"path": "relative/catalog", "override": True}]}, base_dir=None)


def test_load_catalog_accepts_explicit_base_dir(tmp_path):
    from livingproof_verifier.catalog import load_catalog

    base = tmp_path / "custom-base"
    _private_scenario(base / "scenarios", "accessible-doorway-ada", "customer-hallway")
    _private_world(base / "worlds", "customer-hallway")
    loaded = load_catalog({"scenarios": ["scenarios"], "worlds": ["worlds"]}, base_dir=base)
    assert "accessible-doorway-ada@0.2.0" in loaded.scenarios
    assert ("customer-hallway", "0.2.0") in loaded.worlds


def test_load_catalog_resolves_relative_base_dir_against_cwd(tmp_path, monkeypatch):
    from livingproof_verifier.catalog import load_catalog

    base = tmp_path / "rel-base"
    _private_scenario(base / "scenarios", "accessible-doorway-ada", "customer-hallway")
    _private_world(base / "worlds", "customer-hallway")
    monkeypatch.chdir(tmp_path)
    loaded = load_catalog(
        {"scenarios": ["scenarios"], "worlds": ["worlds"]}, base_dir=Path("rel-base")
    )
    assert "accessible-doorway-ada@0.2.0" in loaded.scenarios
    assert ("customer-hallway", "0.2.0") in loaded.worlds


@pytest.mark.parametrize("kind", ["scenarios", "worlds"])
def test_invalid_relative_catalog_paths_raise_catalog_error(tmp_path, kind):
    from livingproof_verifier.catalog import CatalogError, load_catalog

    with pytest.raises(CatalogError, match="non-empty path string"):
        load_catalog({kind: [""]}, base_dir=tmp_path)
    with pytest.raises(CatalogError, match="non-empty path string"):
        load_catalog({kind: ["   "]}, base_dir=tmp_path)
    with pytest.raises(CatalogError, match="invalid path"):
        load_catalog({kind: ["bad\x00path"]}, base_dir=tmp_path)
    target = tmp_path / "missing-target"
    dangling = tmp_path / "dangling"
    dangling.symlink_to(target)
    with pytest.raises(
        CatalogError, match=r"path does not exist:.*dangling symlink.*missing-target"
    ):
        load_catalog({kind: ["dangling"]}, base_dir=tmp_path)
    loop_a = tmp_path / "loop-a"
    loop_b = tmp_path / "loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: ["loop-a"]}, base_dir=tmp_path)
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: ["loop-a/child"]}, base_dir=tmp_path)
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: [str(loop_a)]}, base_dir=tmp_path)
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: [str(loop_a / "child")]}, base_dir=tmp_path)
    rel_a = tmp_path / "cyc-a"
    rel_b = tmp_path / "cyc-b"
    rel_a.symlink_to("cyc-b")
    rel_b.symlink_to("cyc-a")
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: ["cyc-a"]}, base_dir=tmp_path)
    self_link = tmp_path / "self-ref"
    self_link.symlink_to("self-ref")
    with pytest.raises(CatalogError, match=r"invalid path.*:\s*Symlink loop"):
        load_catalog({kind: ["self-ref"]}, base_dir=tmp_path)
    long_rel = "real/../" * 600 + "missing"
    with pytest.raises(CatalogError, match=r"invalid path.*File name too long"):
        load_catalog({kind: [long_rel]}, base_dir=tmp_path)


@pytest.mark.parametrize("kind", ["scenarios", "worlds"])
def test_missing_catalog_path_is_refused(workspace, kind):
    missing = workspace["root"] / "does-not-exist"
    with pytest.raises(VerificationExecutionError, match="path does not exist"):
        _run(workspace, BUILTIN, {kind: [str(missing)]})


@pytest.mark.parametrize("kind", ["scenarios", "worlds"])
def test_missing_relative_catalog_path_reports_resolved_path(workspace, kind):
    expected = (workspace["dir"] / "missing-rel").resolve()
    with pytest.raises(
        VerificationExecutionError, match=f"path does not exist: {re.escape(str(expected))}"
    ):
        _run(workspace, BUILTIN, {kind: ["missing-rel"]})
    assert not workspace["out"].exists()


def test_private_scenario_repeating_a_built_in_id_is_refused_unless_override_is_explicit(workspace):
    scenarios = workspace["root"] / "customer"
    folder = scenarios / "walk-hallway"
    folder.mkdir(parents=True)
    spec = json.loads(_builtin_spec())
    spec["parameters"]["command_speed"]["value"] = 0.3
    (folder / "parameters.json").write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="repeats a built-in scenario"):
        _run(workspace, BUILTIN, {"scenarios": [str(scenarios)]})
    outcome = _run(workspace, BUILTIN, {"scenarios": [{"path": str(scenarios), "override": True}]})
    recorded = (_run_dir(outcome) / "scenario" / "parameters.json").read_bytes()
    assert recorded == (folder / "parameters.json").read_bytes()
    assert recorded != _builtin_spec()


def test_private_world_repeating_a_built_in_world_is_refused(workspace):
    from livingproof_worlds import available_worlds, world_bytes

    worlds = workspace["root"] / "customer-worlds"
    target = None
    for entry in available_worlds():
        world_id, version = entry if isinstance(entry, tuple) else (entry["id"], entry["version"])
        target = (world_id, version)
        break
    assert target is not None
    folder = worlds / target[0] / target[1]
    folder.mkdir(parents=True)
    (folder / "world.json").write_bytes(world_bytes(*target))
    with pytest.raises(VerificationExecutionError, match="repeats a built-in world"):
        _run(
            workspace,
            None,
            {"worlds": [str(worlds)]},
            world={"id": target[0], "version": target[1]},
        )


def test_same_scenario_in_two_extra_paths_is_refused(workspace):
    first = workspace["root"] / "a"
    second = workspace["root"] / "b"
    _private_scenario(first, "accessible-doorway-ada")
    _private_scenario(second, "accessible-doorway-ada")
    with pytest.raises(VerificationExecutionError, match="two extra catalog paths"):
        _run(
            workspace,
            "accessible-doorway-ada@0.2.0",
            {"scenarios": [str(first), str(second)]},
        )


def test_invalid_private_scenario_fails_resolution(workspace):
    scenarios = workspace["root"] / "customer"
    folder = _private_scenario(scenarios, "accessible-doorway-ada")
    (folder / "parameters.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="not valid JSON"):
        _run(workspace, "accessible-doorway-ada@0.2.0", {"scenarios": [str(scenarios)]})


def test_extra_paths_work_without_the_optional_world_catalog_package(workspace, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name == "livingproof_worlds" or name.startswith("livingproof_worlds."):
            raise ModuleNotFoundError("No module named 'livingproof_worlds'", name=name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    scenarios = workspace["root"] / "customer" / "scenarios"
    worlds = workspace["root"] / "customer" / "worlds"
    _private_scenario(scenarios, "accessible-doorway-ada", "customer-hallway")
    _private_world(worlds, "customer-hallway")
    outcome = _run(
        workspace,
        "accessible-doorway-ada@0.2.0",
        {"scenarios": [str(scenarios)], "worlds": [str(worlds)]},
        world={"id": "customer-hallway", "version": "0.2.0"},
    )
    run_doc = json.loads((_run_dir(outcome) / "run.json").read_text(encoding="utf-8"))
    assert run_doc["world"]["id"] == "customer-hallway"


def test_loading_uses_no_network_or_git(workspace, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("network access during catalog loading")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            command = args if isinstance(args, (list, tuple)) else [args]
            names = [Path(str(part)).name for part in command]
            if any(name == "git" or name.startswith("git ") for name in names):
                raise AssertionError("git was run during catalog loading")
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    scenarios = workspace["root"] / "customer"
    _private_scenario(scenarios, "accessible-doorway-ada")
    outcome = _run(workspace, "accessible-doorway-ada@0.2.0", {"scenarios": [str(scenarios)]})
    assert json.loads((_run_dir(outcome) / "run.json").read_text())["scenario"]["id"] == (
        "accessible-doorway-ada"
    )


def test_catalog_demo_fixture_records_its_own_scenario_and_world(workspace):
    """The offline demo fixture is recorded under the ids its own files declare."""
    demo = Path(__file__).resolve().parents[1] / "fixtures" / "catalog-demo"
    delivered = workspace["root"] / "delivered"
    shutil.copytree(demo, delivered)
    scenarios = delivered / "scenarios"
    worlds = delivered / "worlds"
    outcome = _run(
        workspace,
        "customer-doorway-80cm@0.1.0",
        {"scenarios": [str(scenarios)], "worlds": [str(worlds)]},
        world={"id": "customer-doorway-80cm", "version": "0.1.0"},
    )
    run_dir = _run_dir(outcome)
    spec = json.loads((run_dir / "scenario" / "parameters.json").read_text(encoding="utf-8"))
    description = json.loads(
        (run_dir / "scenario" / "description.json").read_text(encoding="utf-8")
    )
    world = json.loads((run_dir / "world" / "world.json").read_text(encoding="utf-8"))
    assert spec["scenario"]["id"] == "customer-doorway-80cm"
    assert description["scenario"]["id"] == spec["scenario"]["id"]
    assert description["scenario"]["revision"] == spec["scenario"]["revision"]
    assert description["world"]["id"] == world["id"] == spec["world"]["id"]
    assert description["world"]["content_version"] == world["content_version"]
    assert spec["parameters"]["doorway_clear_width"]["value"] == 0.8
