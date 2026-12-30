# SPDX-License-Identifier: Apache-2.0
"""Choose the verifier distribution for a demo and check the version its runs recorded.

Pull requests, merge queues and pre-release verification test the candidate built from
the checkout. A manually dispatched workflow on the default branch publishes the main
demo, so it uses the released verifier from PyPI.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

import click

STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
PACKAGE_NAME = "livingproof-verifier"
DEFAULT_INDEX_URL = "https://pypi.org/simple"
DEFAULT_WAIT_SECONDS = 300.0
DEFAULT_POLL_INTERVAL = 15.0
RETRYABLE_HTTP_STATUS = frozenset({404, 408, 429, 500, 502, 503, 504})
ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
SIMPLE_ACCEPT = (
    "application/vnd.pypi.simple.v1+json, "
    "application/vnd.pypi.simple.v1+html;q=0.9, "
    "text/html;q=0.8"
)


@dataclass(frozen=True)
class Distribution:
    source: str
    version: str


def wheel_filename(version: str) -> str:
    """Return the expected wheel filename for a released verifier version."""
    if not version or "/" in version or "\\" in version or ".." in version:
        raise ValueError(
            f"Invalid verifier version {version!r}. Pass a released version such as 20.22.1."
        )
    return f"livingproof_verifier-{version}-py3-none-any.whl"


def _validate_http_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_URL_SCHEMES or not parts.netloc:
        raise ValueError(f"Expected an http or https URL, got {url!r}.")
    return url


class _SimpleLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._current_href: str | None = None
        self._current_text: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            href = dict(attrs).get("href")
            if href is not None:
                self._current_href = href
                self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_href is not None:
            self.links.append((self._current_href, "".join(self._current_text).strip()))
            self._current_href = None
            self._current_text = []


def _split_url_and_sha256(raw_url: str, base_url: str) -> tuple[str, str | None]:
    resolved = urllib.parse.urljoin(base_url, raw_url)
    parts = urllib.parse.urlsplit(resolved)
    sha256: str | None = None
    for item in parts.fragment.split("&"):
        if item.startswith("sha256="):
            sha256 = item.removeprefix("sha256=") or None
            break
    clean = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    return clean, sha256


def _find_wheel_in_index(
    body: bytes, content_type: str, base_url: str, filename: str
) -> tuple[str, str | None] | None:
    text = body.decode("utf-8", errors="replace")
    if "json" in content_type.lower():
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError(
                f"Expected a JSON object from {base_url}, got {type(payload).__name__}."
            )
        files = payload.get("files")
        if files is None:
            return None
        if not isinstance(files, list):
            raise ValueError(
                f"Expected a list for 'files' in JSON response from {base_url}, "
                f"got {type(files).__name__}."
            )
        for entry in files:
            if isinstance(entry, dict) and entry.get("filename") == filename and entry.get("url"):
                wheel_url, fragment_sha = _split_url_and_sha256(str(entry["url"]), base_url)
                hashes = entry.get("hashes") if isinstance(entry.get("hashes"), dict) else {}
                sha256 = hashes.get("sha256") or fragment_sha
                return wheel_url, (str(sha256) if sha256 else None)
        return None

    parser = _SimpleLinkParser()
    parser.feed(text)
    for href, link_text in parser.links:
        clean_url, fragment_sha = _split_url_and_sha256(href, base_url)
        link_name = link_text or Path(urllib.parse.urlsplit(clean_url).path).name
        if link_name == filename or Path(urllib.parse.urlsplit(clean_url).path).name == filename:
            return clean_url, fragment_sha
    return None


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_URL_OPENER = urllib.request.build_opener(_HttpOnlyRedirectHandler())


def _default_fetch_index(url: str) -> tuple[str, str, bytes]:
    _validate_http_url(url)
    request = urllib.request.Request(url, headers={"Accept": SIMPLE_ACCEPT})
    try:
        with _URL_OPENER.open(request, timeout=30) as response:
            return response.geturl(), response.headers.get("Content-Type", ""), response.read()
    except urllib.error.URLError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise urllib.error.URLError(exc) from exc


def _default_fetch_wheel(url: str) -> bytes:
    _validate_http_url(url)
    request = urllib.request.Request(url)
    try:
        with _URL_OPENER.open(request, timeout=60) as response:
            return response.read()
    except urllib.error.URLError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise urllib.error.URLError(exc) from exc


def released_version(repository: Path) -> str:
    """Return the highest stable release tag reachable from the checked-out commit."""
    done = subprocess.run(
        ["git", "-C", str(repository), "tag", "--merged", "HEAD", "--list", "v*"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode:
        raise ValueError(
            f"Cannot read release tags in {repository}: {done.stderr.strip()}. "
            "Check out a Git repository with its full history and tags, then retry."
        )
    versions = []
    for tag in done.stdout.splitlines():
        match = STABLE.fullmatch(tag.strip())
        if match:
            versions.append(tuple(int(part) for part in match.groups()))
    if not versions:
        raise ValueError(
            f"No stable release tag (vX.Y.Z) is reachable in {repository}. "
            "Fetch the release tags and wait for the release before retrying the demo."
        )
    return ".".join(str(part) for part in max(versions))


def select_distribution(
    repository: Path,
    *,
    candidate_version: str,
    event: str,
    ref: str,
    default_branch: str,
    pre_release: bool,
) -> Distribution:
    if (
        event == "workflow_dispatch"
        and default_branch
        and ref == f"refs/heads/{default_branch}"
        and not pre_release
    ):
        return Distribution("released", released_version(repository))
    return Distribution("candidate", candidate_version)


def download_distribution(
    version: str,
    destination_dir: Path,
    *,
    index_url: str = DEFAULT_INDEX_URL,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    fetch_index: Callable[[str], tuple[str, str, bytes]] | None = None,
    fetch_wheel: Callable[[str], bytes] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, str, float], None] | None = None,
) -> Path:
    """Download the exact released verifier wheel, waiting within bounds for index propagation."""
    if wait_seconds < 0:
        raise ValueError(f"--wait-seconds must be >= 0, got {wait_seconds}.")
    if poll_interval <= 0:
        raise ValueError(f"--poll-interval must be > 0, got {poll_interval}.")
    filename = wheel_filename(version)
    project_url = _validate_http_url(f"{index_url.rstrip('/')}/{PACKAGE_NAME}/")
    index_fetcher = fetch_index or _default_fetch_index
    wheel_fetcher = fetch_wheel or _default_fetch_wheel

    destination_dir.mkdir(parents=True, exist_ok=True)
    target = destination_dir / filename
    part = destination_dir / f".{filename}.part"
    deadline = monotonic() + wait_seconds
    attempt = 0

    while True:
        attempt += 1
        last_reason = f"{filename} is not yet listed"
        wheel_bytes: bytes | None = None
        try:
            final_url, content_type, index_body = index_fetcher(project_url)
            found = _find_wheel_in_index(index_body, content_type, final_url, filename)
            if found is not None:
                wheel_url, expected_sha256 = found
                _validate_http_url(wheel_url)
                fetched_bytes = wheel_fetcher(wheel_url)
                if expected_sha256 is not None:
                    actual_sha256 = hashlib.sha256(fetched_bytes).hexdigest()
                    if actual_sha256.lower() != expected_sha256.lower():
                        raise ValueError(
                            f"SHA-256 mismatch for {filename} from {wheel_url}: "
                            f"expected {expected_sha256}, got {actual_sha256}."
                        )
                wheel_bytes = fetched_bytes
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_HTTP_STATUS:
                raise ValueError(
                    f"Failed to download {filename} from {exc.url or project_url}: "
                    f"HTTP {exc.code} {exc.reason}."
                ) from exc
            last_reason = f"HTTP {exc.code} {exc.reason}"
        except urllib.error.URLError as exc:
            last_reason = f"network error: {exc.reason}"
        except (TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            last_reason = f"network error: {exc}"

        if wheel_bytes is not None:
            try:
                part.write_bytes(wheel_bytes)
                part.replace(target)
                return target
            finally:
                if part.exists():
                    part.unlink()

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError(
                f"Timed out after {wait_seconds:g}s waiting for {filename} at {project_url} "
                f"({last_reason}). Wait for PyPI index propagation and retry the demo."
            )
        delay = min(poll_interval, remaining)
        if on_retry is not None:
            on_retry(attempt, last_reason, delay)
        sleep(delay)


def check_distribution(distribution_dir: Path, expected: str) -> Path:
    """Require exactly one verifier wheel, at the selected version."""
    wheels = sorted(distribution_dir.glob("livingproof_verifier-*.whl"))
    wanted = distribution_dir / wheel_filename(expected)
    if wheels != [wanted]:
        raise ValueError(
            f"Expected only {wanted.name} in {distribution_dir}, found "
            f"{[wheel.name for wheel in wheels]}. Download the selected version again."
        )
    return wanted


def check_recorded_version(output: Path, expected: str) -> list[Path]:
    runs = sorted(output.rglob("run.json"))
    if not runs:
        raise ValueError(f"No run.json found under {output}. Run the demo before checking it.")
    for path in runs:
        run = json.loads(path.read_text(encoding="utf-8"))
        provenance = run.get("provenance") if isinstance(run, dict) else None
        actual = provenance.get("verifier_version") if isinstance(provenance, dict) else None
        if actual != expected:
            raise ValueError(
                f"{path}: provenance.verifier_version is {actual!r}, expected {expected!r}. "
                "Install the selected verifier distribution and run the demo again."
            )
    return runs


@click.group("demo-distribution")
def demo_distribution() -> None:
    """Select and check the verifier distribution used by a demo."""


@demo_distribution.command("select")
@click.option(
    "--repository",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Git checkout whose release tags identify the released verifier.",
)
@click.option(
    "--candidate-version",
    required=True,
    help="Version of the candidate wheel built from the checkout.",
)
@click.option(
    "--default-branch",
    envvar="DEMO_DEFAULT_BRANCH",
    default="main",
    show_default=True,
    help="Default branch whose manual demo installs the released verifier.",
)
@click.option(
    "--pre-release/--no-pre-release",
    default=False,
    envvar="DEMO_PRE_RELEASE",
    help="Always use the candidate, because this verification precedes a release.",
)
def select_command(
    repository: Path, candidate_version: str, default_branch: str, pre_release: bool
) -> None:
    """Select the released verifier for a published main demo, otherwise the candidate.

    Writes source and version to GITHUB_OUTPUT when that variable is set.

    \b
    Example:
      livingproof-verifier demo-distribution select --repository . --candidate-version 20.22.1.dev1
    """
    try:
        selected = select_distribution(
            repository,
            candidate_version=candidate_version,
            event=os.environ.get("GITHUB_EVENT_NAME", ""),
            ref=os.environ.get("GITHUB_REF", ""),
            default_branch=default_branch,
            pre_release=pre_release,
        )
        click.echo(json.dumps({"source": selected.source, "version": selected.version}))
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as handle:
                handle.write(f"source={selected.source}\nversion={selected.version}\n")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@demo_distribution.command("download")
@click.option(
    "--version",
    "expected",
    required=True,
    help="Exact released verifier version to download.",
)
@click.option(
    "--dest",
    "destination_dir",
    type=click.Path(file_okay=False, path_type=Path),
    required=True,
    help="Destination folder for the downloaded verifier wheel.",
)
@click.option(
    "--index-url",
    default=DEFAULT_INDEX_URL,
    show_default=True,
    help="Simple package index URL.",
)
@click.option(
    "--wait-seconds",
    type=click.FloatRange(min=0.0),
    default=DEFAULT_WAIT_SECONDS,
    show_default=True,
    help="Maximum seconds to wait for the exact release to appear on the index.",
)
@click.option(
    "--poll-interval",
    type=click.FloatRange(min=0.01),
    default=DEFAULT_POLL_INTERVAL,
    show_default=True,
    help="Seconds to sleep between download attempts.",
)
def download_command(
    expected: str,
    destination_dir: Path,
    index_url: str,
    wait_seconds: float,
    poll_interval: float,
) -> None:
    """Download the exact released verifier wheel with a bounded propagation wait.

    \b
    Example:
      livingproof-verifier demo-distribution download --version 20.22.1 --dest dist/
    """

    def _log_retry(attempt: int, reason: str, delay: float) -> None:
        click.echo(
            f"Attempt {attempt}: {wheel_filename(expected)} unavailable ({reason}); "
            f"retrying in {delay:g}s...",
            err=True,
        )

    try:
        wheel = download_distribution(
            expected,
            destination_dir,
            index_url=index_url,
            wait_seconds=wait_seconds,
            poll_interval=poll_interval,
            on_retry=_log_retry,
        )
        click.echo(f"Downloaded verifier distribution: {wheel}")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@demo_distribution.command("check")
@click.option("--version", "expected", required=True, help="Selected verifier version.")
@click.option(
    "--distribution-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Folder containing the downloaded verifier wheel.",
)
@click.option(
    "--output",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Demo output folder whose run.json files must record the selected version.",
)
def check_command(expected: str, distribution_dir: Path | None, output: Path | None) -> None:
    """Check that the downloaded wheel and recorded runs use the selected version.

    \b
    Example:
      livingproof-verifier demo-distribution check --version 20.22.0 --output out/
    """
    if distribution_dir is None and output is None:
        raise click.UsageError(
            "Give --distribution-dir or --output, for example: "
            "livingproof-verifier demo-distribution check --version 20.22.0 --output out/"
        )
    try:
        if distribution_dir is not None:
            wheel = check_distribution(distribution_dir, expected)
            click.echo(f"Verifier distribution: {wheel.name}")
        if output is not None:
            for path in check_recorded_version(output, expected):
                click.echo(f"{path}: provenance.verifier_version {expected}")
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
