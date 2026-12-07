# SPDX-License-Identifier: Apache-2.0
"""Tests for PyPI release handoff authentication and staging."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pypi_handoff", ROOT / "tools/pypi_handoff.py")
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)


def test_eligible_tags():
    assert not handoff.eligible("v8.0.0")
    assert not handoff.eligible("v1.1.0")
    assert not handoff.eligible("v8.0.1-rc.1")
    assert handoff.eligible("v8.0.1")
    assert handoff.eligible("v8.1.0")


def test_authenticate_validates_run_jobs_and_tag(monkeypatch):
    sha = "a" * 40
    monkeypatch.setattr(handoff, "git", lambda *args: sha)

    def fake_api(path):
        if path == "actions/runs/123":
            return {
                "id": 123,
                "path": handoff.RELEASE_WORKFLOW,
                "event": "push",
                "head_branch": "main",
                "head_sha": sha,
                "head_repository": {"full_name": handoff.REPO},
            }
        if path == "actions/runs/123/jobs":
            return {
                "jobs": [
                    {
                        "name": "release / release",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": sha,
                    },
                    {
                        "name": "publish",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": sha,
                    },
                ]
            }
        raise AssertionError(path)

    monkeypatch.setattr(handoff, "api", fake_api)
    handoff.authenticate("v8.0.1", sha, "123")


def test_stage_verifies_checksums_and_copies_distributions(tmp_path):
    sha = "b" * 40
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    whl = downloads / "livingproof_verifier-8.0.1-py3-none-any.whl"
    sdist = downloads / "livingproof_verifier-8.0.1.tar.gz"
    whl.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    whl_hash = hashlib.sha256(b"wheel-bytes").hexdigest()
    sdist_hash = hashlib.sha256(b"sdist-bytes").hexdigest()
    (downloads / "SHA256SUMS").write_text(
        f"{whl_hash}  {whl.name}\n{sdist_hash}  {sdist.name}\n",
        encoding="utf-8",
    )
    release_json = tmp_path / "release.json"
    release_json.write_text(
        json.dumps(
            {
                "html_url": f"https://github.com/{handoff.REPO}/releases/tag/v8.0.1",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {"name": whl.name, "state": "uploaded", "digest": f"sha256:{whl_hash}"},
                    {"name": sdist.name, "state": "uploaded", "digest": f"sha256:{sdist_hash}"},
                ],
            }
        ),
        encoding="utf-8",
    )

    out = tmp_path / "pypi-dist"
    checksums = handoff.stage(release_json, downloads, out, "v8.0.1", sha)
    assert checksums == f"{whl_hash}  {whl.name}\n{sdist_hash}  {sdist.name}\n"
    assert (out / whl.name).read_bytes() == b"wheel-bytes"
    assert (out / sdist.name).read_bytes() == b"sdist-bytes"

    (downloads / "SHA256SUMS").write_text(f"{'0' * 64}  {whl.name}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        handoff.stage(release_json, downloads, tmp_path / "bad", "v8.0.1", sha)
