# SPDX-License-Identifier: Apache-2.0
"""The CLI tests pass at the lowest click this package declares (click>=8.1)."""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Every test module that drives the CLI through click.testing.
CLICK_TESTS = ["test_cli.py", "test_run_folder.py", "test_run_interface.py", "test_runner.py"]


def _click_floor() -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    (floor,) = [m[1] for d in project["dependencies"] if (m := re.fullmatch(r"click>=([\d.]+)", d))]
    return floor


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_cli_tests_pass_at_the_declared_click_floor(tmp_path):
    venv = tmp_path / "venv"
    python = venv / "bin" / "python"
    env = {
        k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    def run(*args, **kwargs):
        return subprocess.run(args, env=env, capture_output=True, text=True, check=False, **kwargs)

    for step in (
        ["uv", "venv", "--quiet", "--python", sys.executable, str(venv)],
        ["uv", "pip", "install", "--quiet", "--python", str(python), "pytest"],
        [
            "uv",
            "pip",
            "install",
            "--quiet",
            "--python",
            str(python),
            "--resolution",
            "lowest-direct",
            str(ROOT),
        ],
    ):
        done = run(*step)
        assert done.returncode == 0, f"{step}\n{done.stdout}\n{done.stderr}"

    version = run(str(python), "-c", "import importlib.metadata as m; print(m.version('click'))")

    def padded(v):
        return [*map(int, v.split(".")), 0, 0][:3]

    assert padded(version.stdout.strip()) == padded(_click_floor()), version.stdout

    tests = run(
        str(python),
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        *(str(ROOT / "tests" / name) for name in CLICK_TESTS),
        cwd=tmp_path,
    )
    assert tests.returncode == 0, tests.stdout + tests.stderr
