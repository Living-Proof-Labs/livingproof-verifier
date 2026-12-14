# SPDX-License-Identifier: Apache-2.0
"""Candidate and release packaging use the shared package-python action.

These checks fail if either packaging job goes back to an ad hoc build, loses
the candidate version wiring, or stops feeding the built wheel to the mock system test.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def _job(workflow: str, job: str) -> str:
    text = (WORKFLOWS / workflow).read_text()
    match = re.search(rf"^  {re.escape(job)}:\s*$", text, re.MULTILINE)
    assert match, f"missing job {job!r} in {workflow}"
    rest = text[match.end() :]
    end = re.search(r"^  \S", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def _package_step(block: str) -> str:
    match = re.search(r"^      - name: [^\n]*\n        id: package\n", block, re.MULTILINE)
    assert match, "missing the package step with id: package"
    rest = block[match.end() :]
    end = re.search(r"^      - ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def test_candidate_build_uses_candidate_version():
    job = _job("verify.yml", "package-candidate")
    step = _package_step(job)
    assert "version: ${{ needs.release-candidate.outputs.pep440-version }}" in step
    assert "out-dir: dist" in step
    assert "smoke-import: livingproof_verifier" in step
    for output in ("version", "wheel-name", "wheel-sha256"):
        assert f"{output}: ${{{{ steps.package.outputs.{output} }}}}" in job
    assert "task package" not in job
    assert "path: dist/" in job


def test_release_build_uses_the_tag():
    job = _job("release.yml", "package")
    step = _package_step(job)
    assert "out-dir: dist" in step
    assert "smoke-import: livingproof_verifier" in step
    # A tagged release takes its version from the checked-out tag, never an override.
    assert "version:" not in step
    assert "ref: ${{ needs.release.outputs.git-tag }}" in job
    assert "task package" not in job


def test_mock_system_test_consumes_the_built_candidate():
    candidate = _job("verify.yml", "package-candidate")
    mock = _job("verify.yml", "system-test-mock")
    name = "verifier-candidate-dist-${{ github.event.pull_request.head.sha || github.sha }}"
    assert f"name: {name}" in candidate
    assert f"candidate-artifact: {name}" in mock
    assert "needs: [package-candidate, system-test-inputs]" in mock
    # Without !cancelled() a skipped release-candidate (merge_group, push) would skip this job.
    assert (
        "if: ${{ !cancelled() && needs.package-candidate.result == 'success' && "
        "needs.system-test-inputs.result == 'success' }}"
    ) in mock
    assert (
        "if: ${{ !cancelled() && (needs.release-candidate.result == 'success' || "
        "needs.release-candidate.result == 'skipped') }}" in candidate
    )
