# SPDX-License-Identifier: Apache-2.0
"""Verify versioned report cutover wiring in release and PR preview workflows."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _step_block(text: str, name: str) -> str:
    match = re.search(
        rf"^      - name: {re.escape(name)}\n(.*?)(?=^      - |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"missing step: {name}"
    return match.group(1)


def _job_block(text: str, job: str) -> str:
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  [a-z0-9-]+:|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"missing job: {job}"
    return match.group(1)


def test_versioned_reports_carry_forward_and_preserve_previous() -> None:
    report_prefix = "Living-Proof-Labs/report-action@"
    previous_site = "previous-site: https://docs.livingprooflabs.com/livingproof-verifier/"
    deploy_text = _job_block((WORKFLOWS / "release.yml").read_text(), "deploy-docs")
    publish = _step_block(deploy_text, "Publish versioned release reports")
    preserve_release = _step_block(deploy_text, "Preserve published versioned reports")
    pin_match = re.search(rf"uses:\s+{re.escape(report_prefix)}([0-9a-f]{{40}})\b", publish)
    assert pin_match is not None
    pin = pin_match.group(1)
    assert "if: steps.download-report.outcome == 'success'" in publish
    assert "viewer-dir: ${{ runner.temp }}/verifier-release-viewer" in publish
    assert "report-version: ${{ needs.release.outputs.version }}" in publish
    assert "if: steps.download-report.outcome != 'success'" in preserve_release
    assert "preserve-previous: 'true'" in preserve_release

    for block in (publish, preserve_release):
        assert f"uses: {report_prefix}{pin}" in block
        assert previous_site in block
        assert "output: ${{ runner.temp }}/release-manual/reports" in block
        assert "upload-artifact: 'false'" in block
        assert "reporter-version: '5.23.0'" in block
        assert "results-version: '4.11.3'" in block

    assemble = _step_block(deploy_text, "Assemble open PR previews")
    assert "overlay-subdir: docs/reports" in assemble
    publish_idx = deploy_text.index("- name: Publish versioned release reports")
    preserve_idx = deploy_text.index("- name: Preserve published versioned reports")
    assemble_idx = deploy_text.index("- name: Assemble open PR previews")
    assert publish_idx < assemble_idx
    assert preserve_idx < assemble_idx

    previews_text = (WORKFLOWS / "manual-previews.yml").read_text()
    preserve = _step_block(previews_text, "Preserve published versioned reports")
    assert f"uses: {report_prefix}{pin}" in preserve
    assert "preserve-previous: 'true'" in preserve
    assert previous_site in preserve
    assert "output: ${{ github.workspace }}/artifacts/manual/html/reports" in preserve
    assert "upload-artifact: 'false'" in preserve
    assert "reporter-version: '5.23.0'" in preserve
    assert "results-version: '4.11.3'" in preserve

    preview_assemble = _step_block(previews_text, "Assemble open PR previews over latest release")
    assert "overlay-subdir: docs/reports" in preview_assemble
    assert previews_text.index("- name: Preserve published versioned reports") < (
        previews_text.index("- name: Assemble open PR previews over latest release")
    )
