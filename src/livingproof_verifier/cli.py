# SPDX-License-Identifier: Apache-2.0
"""Minimal Click CLI for the livingproof capability verify plugin."""

from pathlib import Path

import click

from . import __version__
from .runner import VerificationExecutionError, run_verification


@click.group(name="verifier")
@click.version_option(version=__version__, prog_name="livingproof-verifier")
def verify():
    """Run configured robot trials and write versioned verification results."""


@verify.command("run")
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to the verification run configuration JSON.",
)
@click.option(
    "--output",
    "output_dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory where the versioned run result JSON is written.",
)
def run_command(config_path: Path, output_dir: Path):
    """Run the configured trial and evaluators and write one versioned result."""
    try:
        outcome = run_verification(config_path, output_dir)
    except VerificationExecutionError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Run {outcome.run_id}: {outcome.verdict} -> {outcome.result_path}")
