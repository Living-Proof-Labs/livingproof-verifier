# SPDX-License-Identifier: Apache-2.0
"""The verifier imports the robot contract, never a concrete robot."""

import ast
from importlib.metadata import entry_points
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PACKAGE = SRC / "livingproof_verifier"

# Public names the verifier may import from the livingproof_robot package.
ALLOWED = frozenset(
    {
        "Robot",
        "RobotCapability",
        "RobotObservation",
        "RobotResolutionError",
        "load_robot",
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
