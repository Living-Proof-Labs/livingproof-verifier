# SPDX-License-Identifier: Apache-2.0
"""Choose the verifier distribution for a demo and check the version its runs recorded.

Pull requests, merge queues and pre-release verification test the candidate built from
the checkout. A manually dispatched workflow on the default branch publishes the main
demo, so it uses the released verifier from PyPI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import click

STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


@dataclass(frozen=True)
class Distribution:
    source: str
    version: str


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


def check_distribution(distribution_dir: Path, expected: str) -> Path:
    """Require exactly one verifier wheel, at the selected version."""
    wheels = sorted(distribution_dir.glob("livingproof_verifier-*.whl"))
    wanted = distribution_dir / f"livingproof_verifier-{expected}-py3-none-any.whl"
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
