# SPDX-License-Identifier: Apache-2.0
"""The published main demo installs the released verifier; other demos test the candidate (#180)."""

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "initial")
    for tag in ("v20.9.0", "v20.22.0", "v20.23.0.dev1", "v99.0.0-rc1"):
        _git(repo, "tag", tag)
    return repo


@pytest.mark.parametrize(
    ("event", "ref", "pre_release", "source", "expected"),
    [
        ("workflow_dispatch", "refs/heads/main", "false", "released", "20.22.0"),
        ("workflow_dispatch", "refs/heads/feature", "false", "candidate", "20.22.1.dev1"),
        ("workflow_dispatch", "refs/heads/main", "true", "candidate", "20.22.1.dev1"),
        ("pull_request", "refs/pull/1/merge", "false", "candidate", "20.22.1.dev1"),
        (
            "merge_group",
            "refs/heads/gh-readonly-queue/main/pr-1",
            "false",
            "candidate",
            "20.22.1.dev1",
        ),
        ("push", "refs/heads/main", "false", "candidate", "20.22.1.dev1"),
    ],
)
def test_selects_released_verifier_only_for_published_main_demo(
    repository: Path,
    tmp_path: Path,
    event: str,
    ref: str,
    pre_release: str,
    source: str,
    expected: str,
) -> None:
    # A newer release on another branch must not be selected.
    _git(repository, "checkout", "-q", "-b", "other")
    _git(repository, "commit", "-q", "--allow-empty", "-m", "other")
    _git(repository, "tag", "v21.0.0")
    _git(repository, "checkout", "-q", "--detach", "HEAD~1")

    output = tmp_path / "github-output"
    result = CliRunner().invoke(
        verify,
        [
            "demo-distribution",
            "select",
            "--repository",
            str(repository),
            "--candidate-version",
            "20.22.1.dev1",
        ],
        env={
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": ref,
            "GITHUB_OUTPUT": str(output),
            "DEMO_DEFAULT_BRANCH": "main",
            "DEMO_PRE_RELEASE": pre_release,
        },
    )
    assert result.exit_code == 0, result.output
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"source={source}",
        f"version={expected}",
    ]


def test_published_demo_fails_without_a_release(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "initial")
    result = CliRunner().invoke(
        verify,
        [
            "demo-distribution",
            "select",
            "--repository",
            str(tmp_path),
            "--candidate-version",
            "1.0.0.dev1",
        ],
        env={
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main",
            "DEMO_DEFAULT_BRANCH": "main",
            "DEMO_PRE_RELEASE": "false",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        },
    )
    assert result.exit_code == 1
    assert "No stable release tag" in result.output
    assert not (tmp_path / "output").exists()


def test_refuses_candidate_wheel_and_runs_when_release_is_expected(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    candidate = dist / "livingproof_verifier-20.21.2.dev2-py3-none-any.whl"
    candidate.write_bytes(b"candidate")
    runner = CliRunner()
    args = ["demo-distribution", "check", "--version", "20.22.0"]
    result = runner.invoke(verify, [*args, "--distribution-dir", str(dist)])
    assert result.exit_code == 1
    assert "20.21.2.dev2" in result.output

    candidate.unlink()
    (dist / "livingproof_verifier-20.22.0-py3-none-any.whl").write_bytes(b"release")
    output = tmp_path / "out"
    run = output / "runs" / "one" / "run.json"
    run.parent.mkdir(parents=True)
    run.write_text(json.dumps({"provenance": {"verifier_version": "20.21.2.dev2"}}))
    check = [*args, "--distribution-dir", str(dist), "--output", str(output)]
    result = runner.invoke(verify, check)
    assert result.exit_code == 1
    assert "provenance.verifier_version" in result.output

    run.write_text(json.dumps({"provenance": {"verifier_version": "20.22.0"}}))
    result = runner.invoke(verify, check)
    assert result.exit_code == 0, result.output

    run.unlink()
    result = runner.invoke(verify, [*args, "--output", str(output)])
    assert result.exit_code == 1
    assert "No run.json" in result.output


def test_workflow_downloads_selected_verifier_and_checks_before_publishing() -> None:
    workflow = (ROOT / ".github/workflows/verify.yml").read_text()
    start = workflow.index("  catalog-offline-preview:\n")
    job = workflow[start : workflow.index("  verification-gate:\n")]
    release = (ROOT / ".github/workflows/release.yml").read_text()

    assert "livingproof-verifier demo-distribution select" in job
    assert "inputs.pre-release" in job
    assert "fetch-tags: true" in job
    assert "uses: ./.github/workflows/verify.yml\n    with:\n      pre-release: true" in release

    candidate = job.index("      - name: Download candidate distribution")
    released = job.index("      - name: Download released verifier from PyPI")
    wheel_check = job.index("      - name: Check the downloaded verifier version")
    install = job.index("      - name: Install selected verifier and scenario evaluator in image")
    recorded = job.index("      - name: Check recorded verifier version")
    upload = job.index("      - name: Upload offline run results")

    assert "if: steps.distribution.outputs.source == 'candidate'" in job[candidate:released]
    assert "if: steps.distribution.outputs.source == 'released'" in job[released:wheel_check]
    assert "--index-url https://pypi.org/simple" in job[released:wheel_check]
    assert "DEMO_VERSION" in job[released:wheel_check]
    assert "livingproof-verifier demo-distribution check" in job[recorded:upload]
    assert candidate < released < wheel_check < install < recorded < upload
