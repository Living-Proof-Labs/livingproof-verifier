# SPDX-License-Identifier: Apache-2.0
"""Verify versioned report cutover wiring in release and PR preview workflows."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_versioned_reports_cutover_and_preserve_previous() -> None:
    report_prefix = "Living-Proof-Labs/report-action@"
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text())
    deploy_steps = release["jobs"]["deploy-docs"]["steps"]
    publish = next(
        s for s in deploy_steps if s.get("name") == "Publish initial versioned release reports"
    )
    assert publish["uses"].startswith(report_prefix)
    pin = publish["uses"].removeprefix(report_prefix)
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    assert publish["with"]["viewer-dir"] == "${{ runner.temp }}/verifier-release-viewer"
    assert publish["with"]["report-version"] == "${{ needs.release.outputs.version }}"
    assert publish["with"]["output"] == "${{ runner.temp }}/release-manual/reports"
    assert publish["with"]["upload-artifact"] == "false"
    assert publish["with"]["reporter-version"] == "5.23.0"
    assert publish["with"]["results-version"] == "4.11.3"
    assert "previous-site" not in publish["with"]

    assemble = next(s for s in deploy_steps if s.get("name") == "Assemble open PR previews")
    assert assemble["with"]["overlay-subdir"] == "docs/reports"
    deploy_names = [s.get("name") for s in deploy_steps]
    assert deploy_names.index("Publish initial versioned release reports") < deploy_names.index(
        "Assemble open PR previews"
    )

    previews = yaml.safe_load((WORKFLOWS / "manual-previews.yml").read_text())
    preview_steps = previews["jobs"]["publish-previews"]["steps"]
    preserve = next(
        s for s in preview_steps if s.get("name") == "Preserve published versioned reports"
    )
    assert preserve["uses"] == f"{report_prefix}{pin}"
    assert preserve["with"]["preserve-previous"] == "true"
    assert (
        preserve["with"]["previous-site"]
        == "https://docs.livingprooflabs.com/livingproof-verifier/"
    )
    assert preserve["with"]["output"] == "${{ github.workspace }}/artifacts/manual/html/reports"
    assert preserve["with"]["upload-artifact"] == "false"
    assert preserve["with"]["reporter-version"] == "5.23.0"
    assert preserve["with"]["results-version"] == "4.11.3"

    preview_assemble = next(s for s in preview_steps if s.get("id") == "assemble")
    assert preview_assemble["with"]["overlay-subdir"] == "docs/reports"
    preview_names = [s.get("name") for s in preview_steps]
    assert preview_names.index("Preserve published versioned reports") < preview_names.index(
        "Assemble open PR previews over latest release"
    )
