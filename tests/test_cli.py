# SPDX-License-Identifier: Apache-2.0
"""CLI contract tests for livingproof-verifier."""

import tomllib
from importlib import metadata
from pathlib import Path

from click.testing import CliRunner
from packaging.requirements import Requirement

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import RunOutcome, VerificationExecutionError


def test_verify_help_exposes_run_and_update_evaluator():
    runner = CliRunner()
    result = runner.invoke(verify, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output
    assert list(verify.commands) == ["run", "update-evaluator"]


def test_verify_run_help():
    runner = CliRunner()
    result = runner.invoke(verify, ["run", "--help"])
    assert result.exit_code == 0
    assert "--config" in result.output
    assert "--output" in result.output
    assert "--github-output" in result.output
    assert "GITHUB_OUTPUT" in result.output


def test_verify_version():
    runner = CliRunner()
    result = runner.invoke(verify, ["--version"])
    assert result.exit_code == 0
    assert "livingproof-verifier" in result.output


def test_verify_run_surfaces_execution_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    github_output = tmp_path / "github-output.txt"

    def boom(cfg, out, **kwargs):
        raise VerificationExecutionError("evaluator missing")

    monkeypatch.setattr("livingproof_verifier.cli.run_verification", boom)
    result = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "out"),
            "--github-output",
            str(github_output),
        ],
    )
    assert result.exit_code == 1
    assert "evaluator missing" in result.output
    assert not github_output.exists()


def test_verify_run_writes_github_output_on_recorded_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    run_json = tmp_path / "out" / "runs" / "0123" / "run.json"
    github_output = tmp_path / "github-output.txt"

    def recorded_boom(cfg, out, **kwargs):
        outcome = RunOutcome(
            run_id="0123",
            verdict="INCONCLUSIVE",
            result_path=run_json,
            result={"id": "0123", "verdict": "INCONCLUSIVE"},
        )
        raise VerificationExecutionError(
            f"Simulator failed. The trial is recorded as ERROR in {run_json}.",
            outcome=outcome,
        )

    monkeypatch.setattr("livingproof_verifier.cli.run_verification", recorded_boom)
    result = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "out"),
            "--github-output",
            str(github_output),
        ],
    )
    assert result.exit_code == 1
    assert "Simulator failed." in result.output
    assert github_output.read_text(encoding="utf-8").splitlines() == [
        f"run_json={run_json}",
        "run_id=0123",
        "verdict=INCONCLUSIVE",
    ]


def test_verify_run_reports_github_output_write_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    parent_file = tmp_path / "not-a-dir"
    parent_file.write_text("file", encoding="utf-8")
    github_output = parent_file / "github-output.txt"
    run_json = tmp_path / "out" / "runs" / "0123" / "run.json"

    def ok(cfg, out, **kwargs):
        return RunOutcome(
            run_id="0123",
            verdict="PASS",
            result_path=run_json,
            result={"id": "0123", "verdict": "PASS"},
        )

    monkeypatch.setattr("livingproof_verifier.cli.run_verification", ok)
    result = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "out"),
            "--github-output",
            str(github_output),
        ],
    )
    assert result.exit_code == 1
    assert "Cannot write GitHub output" in result.output
    assert "Traceback" not in result.output


def test_verify_run_reports_github_output_write_error_after_recorded_error(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    parent_file = tmp_path / "not-a-dir"
    parent_file.write_text("file", encoding="utf-8")
    github_output = parent_file / "github-output.txt"
    run_json = tmp_path / "out" / "runs" / "0123" / "run.json"

    def recorded_boom(cfg, out, **kwargs):
        outcome = RunOutcome(
            run_id="0123",
            verdict="INCONCLUSIVE",
            result_path=run_json,
            result={"id": "0123", "verdict": "INCONCLUSIVE"},
        )
        raise VerificationExecutionError("Simulator failed.", outcome=outcome)

    monkeypatch.setattr("livingproof_verifier.cli.run_verification", recorded_boom)
    result = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "out"),
            "--github-output",
            str(github_output),
        ],
    )
    assert result.exit_code == 1
    assert "Simulator failed." in result.output
    assert "cannot write GitHub output" in result.output
    assert "Traceback" not in result.output


def test_does_not_depend_on_umbrella_cli():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert not any(Requirement(dep).name == "livingproof" for dep in deps)
    requires = metadata.requires("livingproof-verifier") or []
    assert not any(req.startswith("livingproof ") or req == "livingproof" for req in requires)
