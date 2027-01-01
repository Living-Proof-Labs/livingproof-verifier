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

    image_pattern = (
        r"image: ghcr\.io/living-proof-labs/livingproof:"
        r"([0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64})\b"
    )
    for block in (publish, preserve_release):
        assert f"uses: {report_prefix}{pin}" in block
        assert previous_site in block
        assert "output: ${{ runner.temp }}/release-manual/reports" in block
        assert "upload-artifact: 'false'" in block
        assert re.search(image_pattern, block) is not None
        assert "reporter-version:" not in block
        assert "results-version:" not in block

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
    assert re.search(image_pattern, preserve) is not None
    assert "reporter-version:" not in preserve
    assert "results-version:" not in preserve

    preview_assemble = _step_block(previews_text, "Assemble open PR previews over latest release")
    assert "overlay-subdir: docs/reports" in preview_assemble
    assert previews_text.index("- name: Preserve published versioned reports") < (
        previews_text.index("- name: Assemble open PR previews over latest release")
    )


def test_renovate_tracks_versioned_report_images() -> None:
    """Renovate must extract report-action image pins and exclude -development tags."""
    import json

    renovate = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    image_re = re.compile(
        r"^[ \t]+image:[ \t]+(ghcr\.io/living-proof-labs/livingproof:"
        r"[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64})[ \t]*$",
        re.MULTILINE,
    )
    targets = {
        ".github/workflows/release.yml": 2,
        ".github/workflows/manual-previews.yml": 1,
    }
    for rel_path, expected_count in targets.items():
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "reporter-version:" not in text
        assert "results-version:" not in text
        expected_refs = image_re.findall(text)
        assert len(expected_refs) == expected_count
        matched = []
        for manager in renovate.get("customManagers", []):
            file_patterns = [
                re.compile(p.strip("/")) for p in manager.get("managerFilePatterns", [])
            ]
            if not any(p.fullmatch(rel_path) for p in file_patterns):
                continue
            for pattern in manager.get("matchStrings", []):
                py_pattern = pattern.replace("(?<", "(?P<")
                for m in re.finditer(py_pattern, text):
                    matched.append((manager, m.groupdict()))
        assert len(matched) == expected_count
        for (manager, groups), ref in zip(matched, expected_refs, strict=True):
            assert manager["depNameTemplate"] == "ghcr.io/living-proof-labs/livingproof"
            assert manager["datasourceTemplate"] == "docker"
            assert manager["versioningTemplate"] == "docker"
            expected_version, expected_digest = ref.split(":", 1)[1].split("@", 1)
            assert groups["currentValue"] == expected_version
            assert groups["currentDigest"] == expected_digest
            dev_text = text.replace(f"{expected_version}@", f"{expected_version}-development@")
            py_pattern = manager["matchStrings"][0].replace("(?<", "(?P<")
            assert not re.search(py_pattern, dev_text)

    allowed_rules = [
        rule
        for rule in renovate.get("packageRules", [])
        if rule.get("matchManagers") == ["custom.regex"]
        and rule.get("matchDatasources") == ["docker"]
        and rule.get("matchPackageNames") == ["ghcr.io/living-proof-labs/livingproof"]
    ]
    assert len(allowed_rules) == 1
    allowed = re.compile(allowed_rules[0]["allowedVersions"].strip("/"))
    assert allowed.fullmatch("17.9.38")
    assert not allowed.fullmatch("17.9.38-development")
