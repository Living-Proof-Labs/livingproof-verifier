# SPDX-License-Identifier: Apache-2.0
"""CLI contract tests for livingproof-verifier."""

import tomllib
from importlib import metadata
from pathlib import Path

from click.testing import CliRunner
from packaging.requirements import Requirement

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import VerificationExecutionError


def test_verify_help_exposes_run_and_grade():
    runner = CliRunner()
    result = runner.invoke(verify, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output
    assert "grade" in result.output
    assert list(verify.commands) == ["run", "grade"]


def test_verify_run_help():
    runner = CliRunner()
    result = runner.invoke(verify, ["run", "--help"])
    assert result.exit_code == 0
    assert "--config" in result.output
    assert "--output" in result.output


def test_verify_version():
    runner = CliRunner()
    result = runner.invoke(verify, ["--version"])
    assert result.exit_code == 0
    assert "livingproof-verifier" in result.output


def test_verify_run_surfaces_execution_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")

    def boom(cfg, out, **kwargs):
        raise VerificationExecutionError("evaluator missing")

    monkeypatch.setattr("livingproof_verifier.cli.run_verification", boom)
    result = CliRunner().invoke(
        verify, ["run", "--config", str(config), "--output", str(tmp_path / "out")]
    )
    assert result.exit_code == 1
    assert "evaluator missing" in result.output


def test_does_not_depend_on_umbrella_cli():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert not any(Requirement(dep).name == "livingproof" for dep in deps)
    requires = metadata.requires("livingproof-verifier") or []
    assert not any(req.startswith("livingproof ") or req == "livingproof" for req in requires)
