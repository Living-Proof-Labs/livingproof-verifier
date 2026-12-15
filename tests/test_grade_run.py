# SPDX-License-Identifier: Apache-2.0
"""Tests for re-grading an existing run folder after late evaluators are added."""

from __future__ import annotations

import json
from pathlib import Path

import livingproof_results
from click.testing import CliRunner
from livingproof_results import GOLDEN_RUN_ID

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import grade_run


def _copy_golden_run(tmp_path: Path) -> Path:
    import shutil

    golden_run = Path(livingproof_results.__file__).parent / "golden" / "runs" / GOLDEN_RUN_ID
    run_dir = tmp_path / "run"
    shutil.copytree(golden_run, run_dir)
    return run_dir


def test_grade_run_counts_late_fail_evaluator(tmp_path: Path) -> None:
    run_dir = _copy_golden_run(tmp_path)
    run_json = run_dir / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    assert manifest["verdict"] == "PASS"

    manifest["evaluators"].append(
        {
            "id": "late-reviewer",
            "title": "Late reviewer",
            "version": "1.0.0",
            "verdict": "FAIL",
        }
    )
    run_json.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    verdict = grade_run(run_dir)
    assert verdict == "FAIL"
    updated = json.loads(run_json.read_text(encoding="utf-8"))
    assert updated["verdict"] == "FAIL"


def test_grade_run_counts_late_inconclusive_evaluator(tmp_path: Path) -> None:
    run_dir = _copy_golden_run(tmp_path)
    run_json = run_dir / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    manifest["evaluators"].append(
        {
            "id": "late-reviewer",
            "title": "Late reviewer",
            "version": "1.0.0",
            "verdict": "INCONCLUSIVE",
        }
    )
    run_json.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    verdict = grade_run(run_dir)
    assert verdict == "INCONCLUSIVE"
    updated = json.loads(run_json.read_text(encoding="utf-8"))
    assert updated["verdict"] == "INCONCLUSIVE"


def test_grade_run_preserves_existing_inconclusive_with_late_pass(tmp_path: Path) -> None:
    run_dir = _copy_golden_run(tmp_path)
    run_json = run_dir / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    manifest["verdict"] = "INCONCLUSIVE"
    manifest["evaluators"].append(
        {
            "id": "late-reviewer",
            "title": "Late reviewer",
            "version": "1.0.0",
            "verdict": "PASS",
        }
    )
    run_json.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    verdict = grade_run(run_dir)
    assert verdict == "INCONCLUSIVE"


def test_cli_grade_updates_run_verdict(tmp_path: Path) -> None:
    run_dir = _copy_golden_run(tmp_path)
    run_json = run_dir / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    manifest["evaluators"].append(
        {
            "id": "late-reviewer",
            "title": "Late reviewer",
            "version": "1.0.0",
            "verdict": "FAIL",
        }
    )
    run_json.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    result = CliRunner().invoke(verify, ["grade", "--run", str(run_dir)])
    assert result.exit_code == 0, result.output
    assert f"Run {run_dir.name}: FAIL" in result.output
    updated = json.loads(run_json.read_text(encoding="utf-8"))
    assert updated["verdict"] == "FAIL"
