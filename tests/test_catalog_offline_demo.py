# SPDX-License-Identifier: Apache-2.0
"""The offline catalog demo uses the scenario evaluator and requires real pose data (#180)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "catalog_offline_demo.py"
FIXTURE = ROOT / "tests" / "fixtures" / "catalog-offline-demo"
WORKFLOW = ROOT / ".github" / "workflows" / "verify.yml"


def _cli(*args: str | Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = None
    if env is not None:
        merged_env = os.environ.copy()
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(TOOL), *map(str, args)],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


def _private(output: Path) -> Path:
    return next(
        p.parent
        for p in output.rglob("run.json")
        if json.loads(p.read_text(encoding="utf-8"))["scenario"]["id"] == "customer-doorway-80cm"
    )


def test_prepared_demo_grades_delivered_and_builtin_scenarios_with_the_scenario_evaluator(
    tmp_path: Path,
) -> None:
    work, catalog = tmp_path / "work", tmp_path / "catalog"
    done = _cli(
        "prepare",
        "--repository",
        ROOT,
        "--work",
        work,
        "--catalog",
        catalog,
        "--evaluator-version",
        "2.8.4",
    )
    assert done.returncode == 0, done.stderr
    for key in ("private", "builtin"):
        config = json.loads((work / f"{key}-config.json").read_text(encoding="utf-8"))
        assert config["evaluators"] == [
            {"package": "livingproof-evaluator-scenario", "version": "2.8.4"}
        ]
        assert "fixture" not in config["trial"]["name"]
        assert config["catalog"]["scenarios"] == [str(catalog / "scenarios")]
        assert "provenance" not in config
    delivered = Path("scenarios/customer-doorway-80cm/parameters.json")
    assert (catalog / delivered).read_bytes() == (
        ROOT / "fixtures/catalog-demo" / delivered
    ).read_bytes()


def test_prepare_records_optional_provenance_block(tmp_path: Path) -> None:
    work, catalog = tmp_path / "work", tmp_path / "catalog"
    commit = "0123456789abcdef0123456789abcdef01234567"
    run_url = "https://github.com/Living-Proof-Labs/livingproof-verifier/actions/runs/999"
    done = _cli(
        "prepare",
        "--repository",
        ROOT,
        "--work",
        work,
        "--catalog",
        catalog,
        "--evaluator-version",
        "2.8.4",
        "--commit",
        commit,
        "--ci-run-url",
        run_url,
    )
    assert done.returncode == 0, done.stderr
    for key in ("private", "builtin"):
        config = json.loads((work / f"{key}-config.json").read_text(encoding="utf-8"))
        assert config["provenance"] == {"commit": commit, "ci_run_url": run_url}


def test_real_pose_runs_are_accepted_as_scenario_grades(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    done = _cli("check", "--output", output)
    assert done.returncode == 0, done.stderr
    assert "offline-private-customer-doorway-80cm" in done.stdout
    assert "offline-builtin-walk-hallway" in done.stdout

    # An honest FAIL from the scenario evaluator remains a valid scenario grade.
    private = _private(output)
    run_path = private / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run["verdict"] = "FAIL"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 0, done.stderr
    assert "offline-private-customer-doorway-80cm: verdict FAIL" in done.stdout


def test_check_enforces_provenance_when_requested(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)

    done = _cli("check", "--output", output, "--require-provenance")
    assert done.returncode == 1
    assert "provenance.commit is missing" in done.stderr

    commit = "abcdef0123456789abcdef0123456789abcdef01"
    run_url = "https://github.com/Living-Proof-Labs/livingproof-verifier/actions/runs/42"
    for run_path in output.rglob("run.json"):
        doc = json.loads(run_path.read_text(encoding="utf-8"))
        doc["provenance"]["commit"] = commit
        doc["provenance"]["ci_run_url"] = run_url
        run_path.write_text(json.dumps(doc), encoding="utf-8")

    done = _cli(
        "check",
        "--output",
        output,
        "--require-provenance",
        "--commit",
        commit,
        "--ci-run-url",
        run_url,
    )
    assert done.returncode == 0, done.stderr

    done = _cli("check", "--output", output, "--commit", "0" * 40)
    assert done.returncode == 1
    assert "does not match expected" in done.stderr


def test_run_passes_and_verifies_commit_and_ci_run_url(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python_bin = bin_dir / "python"
    python_bin.symlink_to(sys.executable)

    work = tmp_path / "work"
    work.mkdir()
    tool_copy = work / "catalog_offline_demo.py"
    shutil.copy(TOOL, tool_copy)

    verifier_bin = bin_dir / "livingproof-verifier"
    verifier_bin.write_text(
        f"""#!{sys.executable}
import json
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
commit = None
ci_run_url = None
if "--commit" in args:
    commit = args[args.index("--commit") + 1]
if "--ci-run-url" in args:
    ci_run_url = args[args.index("--ci-run-url") + 1]

out = Path("out")
if not out.exists():
    shutil.copytree({str(FIXTURE)!r}, out)
for run_path in out.rglob("run.json"):
    doc = json.loads(run_path.read_text(encoding="utf-8"))
    doc["provenance"]["commit"] = commit
    doc["provenance"]["ci_run_url"] = ci_run_url
    run_path.write_text(json.dumps(doc), encoding="utf-8")
""",
        encoding="utf-8",
    )
    verifier_bin.chmod(0o755)

    commit = "1111111111111111111111111111111111111111"
    run_url = "https://github.com/Living-Proof-Labs/livingproof-verifier/actions/runs/12345"
    done = subprocess.run(
        [
            str(python_bin),
            str(tool_copy),
            "run",
            "--work",
            str(work),
            "--commit",
            commit,
            "--ci-run-url",
            run_url,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr

    shutil.rmtree(work / "out")
    env = os.environ.copy()
    env["LIVINGPROOF_VERIFIER_COMMIT"] = commit
    env["LIVINGPROOF_VERIFIER_CI_RUN_URL"] = run_url
    done = subprocess.run(
        [str(python_bin), str(tool_copy), "run", "--work", str(work)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_offline_preview_workflow_passes_provenance_without_network() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "catalog-offline-preview:" in text
    section = text.split("catalog-offline-preview:", 1)[1].split("\n  verification-gate:", 1)[0]
    assert "--network none" in section
    assert "LIVINGPROOF_VERIFIER_COMMIT" in section
    assert "LIVINGPROOF_VERIFIER_CI_RUN_URL" in section
    assert "--commit" in section
    assert "--ci-run-url" in section


def test_fixture_evaluator_grade_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    run_path = _private(output) / "run.json"
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run["evaluators"][0]["id"] = "fixture-evaluator"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "not graded only by the scenario evaluator" in done.stderr


def test_stationary_mock_pose_and_altered_copy_are_refused(tmp_path: Path) -> None:
    output = tmp_path / "out"
    shutil.copytree(FIXTURE, output)
    private = _private(output)
    manifest = json.loads((private / "evidence-manifest/manifest.json").read_text(encoding="utf-8"))
    trial_path = private / "evidence-manifest" / manifest["trial"]["path"]
    trial = json.loads(trial_path.read_text(encoding="utf-8"))
    for observation in trial["observations"]:
        observation["values"]["base_pose"]["position"] = [0.0, 0.0, 0.0]
    trial_path.write_text(json.dumps(trial), encoding="utf-8")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "recorded base did not move" in done.stderr

    shutil.rmtree(output)
    shutil.copytree(FIXTURE, output)
    scenario = _private(output) / "scenario" / "parameters.json"
    scenario.write_bytes(scenario.read_bytes() + b" ")
    done = _cli("check", "--output", output)
    assert done.returncode == 1
    assert "recorded scenario copy does not match" in done.stderr
