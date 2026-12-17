# SPDX-License-Identifier: Apache-2.0
"""Fail if the repository manual, its PR and merge-queue build, or its deploy is removed."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
CONFIG = json.loads((ROOT / "tools/manual/manual.json").read_text())


def _block(text: str, header: str, indent: str) -> str:
    """Return the YAML block that starts at ``indent + header`` up to the next sibling."""
    match = re.search(rf"^{indent}{re.escape(header)}\s*$", text, re.MULTILINE)
    assert match, f"missing {header!r}"
    rest = text[match.end() :]
    end = re.search(rf"^{indent}\S", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def _job(path: Path, name: str) -> str:
    return _block(_block(path.read_text(), "jobs:", ""), f"{name}:", "  ")


def test_repository_manual_files_are_present() -> None:
    for rel in (
        "LICENSE",
        "docs/index.md",
        "docs/contribute.md",
        "tools/manual/build.py",
        "tools/manual/manual.json",
        "tools/manual/mkdocs.yml",
        "tools/manual/requirements.lock",
        "tools/manual/tests/test_manual.py",
        ".github/workflows/manual.yml",
    ):
        assert (ROOT / rel).is_file(), f"missing manual file: {rel}"
    gitignore = (ROOT / ".gitignore").read_text().splitlines()
    assert "__pycache__/" in gitignore, ".gitignore must ignore __pycache__/"


def test_manual_config_names_site_and_related_manuals() -> None:
    mkdocs = (ROOT / "tools/manual/mkdocs.yml").read_text()
    site_url = f"https://docs.livingprooflabs.com/{CONFIG['repository']}/"
    assert re.search(rf"^site_url: {re.escape(site_url)}$", mkdocs, re.MULTILINE), "wrong site_url"
    assert re.search(rf"^site_name: {re.escape(CONFIG['title'])}$", mkdocs, re.MULTILINE)
    assert CONFIG["kind"] in {"cli", "action"}
    assert len(CONFIG["related"]) >= 3, "manual.json must list the related manuals"
    for item in CONFIG["related"]:
        assert item["url"].startswith("https://docs.livingprooflabs.com/"), item


def test_manual_builds_in_verify_on_pull_requests_and_the_merge_queue() -> None:
    verify = (WORKFLOWS / "verify.yml").read_text()
    triggers = _block(verify, "on:", "")
    assert re.search(r"^  pull_request:", triggers, re.MULTILINE), (
        "verify.yml must run on pull_request"
    )
    assert re.search(r"^  merge_group:", triggers, re.MULTILINE), (
        "verify.yml must run on merge_group"
    )
    job = _job(WORKFLOWS / "verify.yml", "manual")
    assert "uses: ./.github/workflows/manual.yml" in job, "verify.yml must call manual.yml"
    gate = _job(WORKFLOWS / "verify.yml", "verification-gate")
    needs = re.search(r"^    needs: \[([^\]]*)\]", gate, re.MULTILINE)
    assert needs and "manual" in [n.strip() for n in needs[1].split(",")], "gate must need manual"
    required = re.search(r"^\s+required-jobs: (.*)$", gate, re.MULTILINE)
    assert required and "manual" in [n.strip() for n in required[1].split(",")], (
        "gate must require the manual job"
    )
    manual = (WORKFLOWS / "manual.yml").read_text()
    assert re.search(r"^  workflow_call:", _block(manual, "on:", ""), re.MULTILINE)
    steps = _job(WORKFLOWS / "manual.yml", "manual")
    shared = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions/build-manual@"
    assert shared in steps, "manual.yml must use shared build-manual action"


def test_release_builds_the_manual_after_release_and_deploys_it() -> None:
    release = WORKFLOWS / "release.yml"
    build = re.search(r"^    needs: \[?([^\]\n]*)\]?$", _job(release, "build-manual"), re.MULTILINE)
    assert build and "release" in [n.strip() for n in build[1].split(",")], (
        "build-manual must need release"
    )
    deploy = re.search(r"^    needs: \[?([^\]\n]*)\]?$", _job(release, "deploy-docs"), re.MULTILINE)
    assert deploy and "build-manual" in [n.strip() for n in deploy[1].split(",")], (
        "deploy-docs must need build-manual"
    )


def test_pages_deploys_use_shared_action_and_attempt_scoped_artifacts() -> None:
    expected_name = "github-pages-${{ github.run_attempt }}"
    shared_deploy = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions/deploy-pages@"
    for workflow_name in ("manual.yml", "manual-previews.yml", "release.yml"):
        text = (WORKFLOWS / workflow_name).read_text()
        assert not re.search(r"uses:\s+actions/deploy-pages@", text), workflow_name
        assert not re.search(r"uses:\s+actions/upload-pages-artifact@", text), workflow_name
        assert f"artifact-name: {expected_name}" in text, workflow_name
        if workflow_name in ("manual-previews.yml", "release.yml"):
            assert shared_deploy in text, workflow_name
            assert f"artifact_name: {expected_name}" in text, workflow_name

