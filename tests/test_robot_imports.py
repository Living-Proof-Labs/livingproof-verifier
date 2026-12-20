# SPDX-License-Identifier: Apache-2.0
"""The verifier imports the robot and simulator contracts, never a concrete robot or simulator."""

import ast
from importlib.metadata import entry_points
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PACKAGE = SRC / "livingproof_verifier"

# Public names the verifier may import from the livingproof_robot package.
ALLOWED = frozenset(
    {
        "ControllableRobot",
        "Robot",
        "RobotCapability",
        "RobotModel",
        "RobotObservation",
        "RobotResolutionError",
        "RobotScenarioConfigError",
        "RobotSchemaError",
        "load_robot",
        "load_scenario_config",
        "validate_command",
        "validate_model",
        "validate_observation_values",
        "validate_targets",
    }
)
CONCRETE_PREFIXES = ("lpl_", "livingproof_unitree", "livingproof_booster")


def _provider_modules() -> set[str]:
    modules = set()
    for entry in entry_points(group="livingproof.robots"):
        module = entry.value.split(":", 1)[0].strip()
        if module:
            modules.add(module)
    return modules


def _forbidden_module(module: str, provider_modules: set[str]) -> str | None:
    if not module:
        return None
    if module == "livingproof_robot" or module.startswith("livingproof_robot."):
        return "import of livingproof_robot or one of its submodules"
    root = module.split(".", 1)[0]
    if root.startswith(CONCRETE_PREFIXES) or module.startswith(CONCRETE_PREFIXES):
        return "concrete robot package"
    for provider in provider_modules:
        if module == provider or module.startswith(provider + "."):
            return f"installed robot provider module {provider}"
    return None


def _import_violations(path: Path, provider_modules: set[str]) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                reason = _forbidden_module(alias.name, provider_modules)
                if reason:
                    found.append(f"{path}:{node.lineno}: import {alias.name} ({reason})")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ""
            names = [alias.name for alias in node.names]
            if module == "livingproof_robot":
                bad = [name for name in names if name not in ALLOWED]
                if bad:
                    found.append(
                        f"{path}:{node.lineno}: from livingproof_robot import {', '.join(bad)}"
                    )
            else:
                reason = _forbidden_module(module, provider_modules)
                if reason:
                    found.append(
                        f"{path}:{node.lineno}: from {module} import {', '.join(names)} ({reason})"
                    )
    return found


def test_verifier_source_imports_no_concrete_robot():
    source_files = [path for path in SRC.rglob("*.py") if path.is_file()]
    assert source_files
    for path in source_files:
        text = path.read_text(encoding="utf-8")
        assert "FakeRobot" not in text, path

    provider_modules = _provider_modules()
    assert provider_modules, "expected the installed livingproof.robots providers"
    violations: list[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        violations.extend(_import_violations(path, provider_modules))
    assert violations == []


# The same rule for simulators: the verifier imports livingproof-sim's contract and
# resolver, never a concrete simulator or the provider module behind an entry point.
SIM_ALLOWED = frozenset(
    {
        "ContractValidationError",
        "ControlledSimulator",
        "EndRequest",
        "EndTrial",
        "RunOutcome",
        "RunResult",
        "SimInfo",
        "SimResolutionError",
        "SimulationObservation",
        "Simulator",
        "classify_run",
        "describe_sim",
        "load_sim",
        "validate_setup",
        "validate_trial",
    }
)
SIM_CONCRETE_PREFIXES = ("livingproof_sim_", "lpl_sim", "mujoco", "gazebo")


def _sim_provider_modules() -> set[str]:
    modules = set()
    for entry in entry_points(group="livingproof.sims"):
        module = entry.value.split(":", 1)[0].strip()
        if module:
            modules.add(module)
    return modules


def _sim_import_violations(path: Path, provider_modules: set[str]) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []

    def forbidden(module: str) -> str | None:
        if module.startswith("livingproof_sim."):
            return "import of a livingproof_sim submodule"
        if module.split(".", 1)[0].startswith(SIM_CONCRETE_PREFIXES):
            return "concrete simulator package"
        for provider in provider_modules:
            if module == provider or module.startswith(provider + "."):
                return f"installed simulator provider module {provider}"
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "livingproof_sim":
                    found.append(f"{path}:{node.lineno}: import livingproof_sim (use names)")
                elif reason := forbidden(alias.name):
                    found.append(f"{path}:{node.lineno}: import {alias.name} ({reason})")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ""
            names = [alias.name for alias in node.names]
            if module == "livingproof_sim":
                bad = [name for name in names if name not in SIM_ALLOWED]
                if bad:
                    found.append(
                        f"{path}:{node.lineno}: from livingproof_sim import {', '.join(bad)}"
                    )
            elif reason := forbidden(module):
                found.append(
                    f"{path}:{node.lineno}: from {module} import {', '.join(names)} ({reason})"
                )
    return found


def test_verifier_source_imports_no_concrete_simulator():
    source_files = sorted(path for path in PACKAGE.rglob("*.py") if path.is_file())
    assert source_files
    for path in source_files:
        assert "FakeSimulator" not in path.read_text(encoding="utf-8"), path

    provider_modules = _sim_provider_modules()
    assert "livingproof_sim.contract" in provider_modules, "expected the mock simulator provider"
    violations: list[str] = []
    for path in source_files:
        violations.extend(_sim_import_violations(path, provider_modules))
    assert violations == []


def test_simulator_guard_catches_a_concrete_import(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text(
        "from livingproof_sim import FakeSimulator\n"
        "from livingproof_sim.contract import SimulationObservation\n"
        "import livingproof_sim_mujoco\n",
        encoding="utf-8",
    )
    found = _sim_import_violations(bad, _sim_provider_modules())
    assert len(found) == 3, found
