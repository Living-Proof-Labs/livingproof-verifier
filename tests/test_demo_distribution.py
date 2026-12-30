# SPDX-License-Identifier: Apache-2.0
"""The published main demo installs the released verifier; other demos test the candidate (#180)."""

import hashlib
import http.client
import json
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.demo_distribution import (
    _default_fetch_index,
    _default_fetch_wheel,
    download_distribution,
)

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


def test_download_retries_until_selected_release_propagates_to_simple_index(tmp_path: Path) -> None:
    wheel_bytes = b"wheel-20.22.1"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    old_only = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.0-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.0-py3-none-any.whl",
                    "hashes": {"sha256": "0" * 64},
                }
            ]
        }
    ).encode()
    with_new = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.0-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.0-py3-none-any.whl",
                    "hashes": {"sha256": "0" * 64},
                },
                {
                    "filename": "livingproof_verifier-20.22.1-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.1-py3-none-any.whl",
                    "hashes": {"sha256": wheel_sha},
                },
            ]
        }
    ).encode()

    index_calls: list[str] = []
    wheel_calls: list[str] = []
    sleeps: list[float] = []
    clock = [0.0]

    def fetch_index(url: str) -> tuple[str, str, bytes]:
        index_calls.append(url)
        body = old_only if len(index_calls) < 3 else with_new
        return url, "application/vnd.pypi.simple.v1+json", body

    def fetch_wheel(url: str) -> bytes:
        wheel_calls.append(url)
        return wheel_bytes

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay

    downloaded = download_distribution(
        "20.22.1",
        tmp_path / "dist",
        index_url="https://pypi.org/simple",
        wait_seconds=60.0,
        poll_interval=15.0,
        fetch_index=fetch_index,
        fetch_wheel=fetch_wheel,
        monotonic=lambda: clock[0],
        sleep=sleep,
    )
    assert index_calls == ["https://pypi.org/simple/livingproof-verifier/"] * 3
    assert wheel_calls == [
        "https://files.example.test/livingproof_verifier-20.22.1-py3-none-any.whl"
    ]
    assert sleeps == [15.0, 15.0]
    assert downloaded == tmp_path / "dist" / "livingproof_verifier-20.22.1-py3-none-any.whl"
    assert downloaded.read_bytes() == wheel_bytes


def test_download_parses_html_simple_index_and_retries_transient_http_errors(
    tmp_path: Path,
) -> None:
    wheel_bytes = b"wheel-html-20.22.1"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    html = (
        "<html><body>"
        f'<a href="../packages/livingproof_verifier-20.22.1-py3-none-any.whl#sha256={wheel_sha}">'
        "livingproof_verifier-20.22.1-py3-none-any.whl</a>"
        "</body></html>"
    ).encode()

    index_attempts = [0]
    wheel_attempts = [0]
    clock = [0.0]

    def fetch_index(url: str) -> tuple[str, str, bytes]:
        index_attempts[0] += 1
        if index_attempts[0] == 1:
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", Message(), None)
        return url, "text/html", html

    def fetch_wheel(url: str) -> bytes:
        wheel_attempts[0] += 1
        if wheel_attempts[0] == 1:
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
        return wheel_bytes

    def sleep(delay: float) -> None:
        clock[0] += delay

    downloaded = download_distribution(
        "20.22.1",
        tmp_path / "dist",
        index_url="https://pypi.org/simple/",
        wait_seconds=30.0,
        poll_interval=10.0,
        fetch_index=fetch_index,
        fetch_wheel=fetch_wheel,
        monotonic=lambda: clock[0],
        sleep=sleep,
    )
    assert index_attempts[0] == 3
    assert wheel_attempts[0] == 2
    assert downloaded.read_bytes() == wheel_bytes


def test_download_times_out_without_falling_back_to_older_release(tmp_path: Path) -> None:
    old_only = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.0-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.0-py3-none-any.whl",
                }
            ]
        }
    ).encode()
    clock = [0.0]
    sleeps: list[float] = []

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay

    with pytest.raises(ValueError, match="Timed out after 25s") as exc_info:
        download_distribution(
            "20.22.1",
            tmp_path / "dist",
            wait_seconds=25.0,
            poll_interval=15.0,
            fetch_index=lambda url: (url, "application/vnd.pypi.simple.v1+json", old_only),
            fetch_wheel=lambda url: pytest.fail(f"Unexpected wheel download: {url}"),
            monotonic=lambda: clock[0],
            sleep=sleep,
        )
    assert "livingproof_verifier-20.22.1-py3-none-any.whl" in str(exc_info.value)
    assert sleeps == [15.0, 10.0]
    assert list((tmp_path / "dist").iterdir()) == []


def test_download_fails_immediately_on_sha256_mismatch_or_non_retryable_http(
    tmp_path: Path,
) -> None:
    bad_index = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.1-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.1-py3-none-any.whl",
                    "hashes": {"sha256": "f" * 64},
                }
            ]
        }
    ).encode()

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        download_distribution(
            "20.22.1",
            tmp_path / "dist1",
            wait_seconds=30.0,
            poll_interval=10.0,
            fetch_index=lambda url: (url, "application/vnd.pypi.simple.v1+json", bad_index),
            fetch_wheel=lambda url: b"corrupt",
            sleep=lambda _: pytest.fail("Should not sleep on checksum mismatch"),
        )
    assert list((tmp_path / "dist1").iterdir()) == []

    def forbidden(url: str) -> tuple[str, str, bytes]:
        raise urllib.error.HTTPError(url, 403, "Forbidden", Message(), None)

    with pytest.raises(ValueError, match="HTTP 403 Forbidden"):
        download_distribution(
            "20.22.1",
            tmp_path / "dist2",
            wait_seconds=30.0,
            poll_interval=10.0,
            fetch_index=forbidden,
            sleep=lambda _: pytest.fail("Should not sleep on HTTP 403"),
        )


def test_download_cli_surfaces_downloaded_wheel_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    expected = dist / "livingproof_verifier-20.22.1-py3-none-any.whl"

    def fake_download(version: str, destination: Path, **kwargs: object) -> Path:
        assert version == "20.22.1"
        assert kwargs["index_url"] == "https://pypi.org/simple"
        destination.mkdir(parents=True, exist_ok=True)
        expected.write_bytes(b"wheel")
        return expected

    monkeypatch.setattr(
        "livingproof_verifier.demo_distribution.download_distribution", fake_download
    )
    result = CliRunner().invoke(
        verify,
        [
            "demo-distribution",
            "download",
            "--version",
            "20.22.1",
            "--dest",
            str(dist),
            "--index-url",
            "https://pypi.org/simple",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "livingproof_verifier-20.22.1-py3-none-any.whl" in result.output

    def fake_timeout(*args: object, **kwargs: object) -> Path:
        raise ValueError("Timed out waiting for release")

    monkeypatch.setattr(
        "livingproof_verifier.demo_distribution.download_distribution", fake_timeout
    )
    failed = CliRunner().invoke(
        verify,
        ["demo-distribution", "download", "--version", "20.22.1", "--dest", str(dist)],
    )
    assert failed.exit_code == 1
    assert "Timed out waiting for release" in failed.output


def test_download_retries_timeout_and_incomplete_read_errors(tmp_path: Path) -> None:
    wheel_bytes = b"wheel-after-transient-read-errors"
    wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
    index_body = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.1-py3-none-any.whl",
                    "url": "https://files.example.test/livingproof_verifier-20.22.1-py3-none-any.whl",
                    "hashes": {"sha256": wheel_sha},
                }
            ]
        }
    ).encode()

    index_calls = [0]
    wheel_calls = [0]
    clock = [0.0]

    def fetch_index(url: str) -> tuple[str, str, bytes]:
        index_calls[0] += 1
        if index_calls[0] == 1:
            raise TimeoutError("timed out reading simple index")
        return url, "application/vnd.pypi.simple.v1+json", index_body

    def fetch_wheel(url: str) -> bytes:
        wheel_calls[0] += 1
        if wheel_calls[0] == 1:
            raise http.client.IncompleteRead(b"partial", 10)
        return wheel_bytes

    def sleep(delay: float) -> None:
        clock[0] += delay

    downloaded = download_distribution(
        "20.22.1",
        tmp_path / "dist",
        wait_seconds=30.0,
        poll_interval=5.0,
        fetch_index=fetch_index,
        fetch_wheel=fetch_wheel,
        monotonic=lambda: clock[0],
        sleep=sleep,
    )
    assert index_calls[0] == 3
    assert wheel_calls[0] == 2
    assert downloaded.read_bytes() == wheel_bytes


def test_default_fetchers_wrap_read_errors_and_reject_non_http_urls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="Expected an http or https URL"):
        download_distribution(
            "20.22.1",
            tmp_path / "dist",
            index_url="file:///etc",
            sleep=lambda _: pytest.fail("Should not sleep on invalid URL"),
        )

    bad_scheme_index = json.dumps(
        {
            "files": [
                {
                    "filename": "livingproof_verifier-20.22.1-py3-none-any.whl",
                    "url": "file:///etc/passwd",
                }
            ]
        }
    ).encode()
    with pytest.raises(ValueError, match="Expected an http or https URL"):
        download_distribution(
            "20.22.1",
            tmp_path / "dist",
            fetch_index=lambda url: (url, "application/vnd.pypi.simple.v1+json", bad_scheme_index),
            sleep=lambda _: pytest.fail("Should not sleep on invalid wheel URL"),
        )

    def raise_incomplete(*args: object, **kwargs: object) -> object:
        raise http.client.IncompleteRead(b"", 5)

    monkeypatch.setattr("livingproof_verifier.demo_distribution._URL_OPENER.open", raise_incomplete)
    with pytest.raises(urllib.error.URLError):
        _default_fetch_index("https://pypi.org/simple/livingproof-verifier/")
    with pytest.raises(urllib.error.URLError):
        _default_fetch_wheel("https://files.example.test/wheel.whl")


def test_download_normalizes_empty_sha256_fragment_and_rejects_malformed_json(
    tmp_path: Path,
) -> None:
    html = (
        b'<a href="https://files.example.test/livingproof_verifier-20.22.1-py3-none-any.whl#sha256=">'
        b"livingproof_verifier-20.22.1-py3-none-any.whl</a>"
    )
    downloaded = download_distribution(
        "20.22.1",
        tmp_path / "dist",
        fetch_index=lambda url: (url, "text/html", html),
        fetch_wheel=lambda url: b"wheel-no-hash",
    )
    assert downloaded.read_bytes() == b"wheel-no-hash"

    with pytest.raises(ValueError, match="Expected a JSON object"):
        download_distribution(
            "20.22.1",
            tmp_path / "dist2",
            fetch_index=lambda url: (url, "application/vnd.pypi.simple.v1+json", b"[]"),
        )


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
    assert "livingproof-verifier demo-distribution download" in job[released:wheel_check]
    assert "--index-url https://pypi.org/simple" in job[released:wheel_check]
    assert "DEMO_VERSION" in job[released:wheel_check]
    assert "livingproof-verifier demo-distribution check" in job[recorded:upload]
    assert candidate < released < wheel_check < install < recorded < upload
