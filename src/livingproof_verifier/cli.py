# SPDX-License-Identifier: Apache-2.0
"""Click CLI for the livingproof verifier plugin (``livingproof verifier run``)."""

from pathlib import Path

import click

from . import __version__
from .runner import VerificationExecutionError, run_verification

RUN_EPILOG = """\b
Example:
  livingproof verifier run --config verifier.json --output results/

\b
Exit codes:
  0  The run completed and its run JSON was written (verdict PASS, FAIL or INCONCLUSIVE).
  1  The run could not execute; no run JSON was written.
  2  Usage error, such as a missing required option.
"""

PLACEHOLDER = "Placeholder: accepted but not wired yet; a warning is printed and it has no effect."


@click.group(name="verifier")
@click.version_option(version=__version__, prog_name="livingproof-verifier")
def verify():
    """Run configured robot trials and write versioned verification results."""


@verify.command("run", epilog=RUN_EPILOG)
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to the verification run configuration JSON. The encouraged way to configure "
    "a run; the inline flags below override it.",
)
@click.option(
    "--output",
    "output_dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory where the run JSON (and later the evidence) is written.",
)
@click.option(
    "--evaluator",
    "evaluators",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Evaluator descriptor JSON. Repeatable. When given, replaces the config's evaluators.",
)
@click.option("--scenario", metavar="TEXT", help=f"Scenario to run. {PLACEHOLDER}")
@click.option("--robot", metavar="TEXT", help=f"Robot to verify. {PLACEHOLDER}")
def run_command(
    config_path: Path,
    output_dir: Path,
    evaluators: tuple[Path, ...],
    scenario: str | None,
    robot: str | None,
):
    """Run the configured trial and evaluators and write one versioned run JSON.

    Inline flags win over the config file.
    """
    for name, value in (("--scenario", scenario), ("--robot", robot)):
        if value is not None:
            click.echo(
                f"Warning: {name} is not wired yet; {value!r} was accepted and ignored.",
                err=True,
            )
    try:
        outcome = run_verification(config_path, output_dir, evaluators=list(evaluators) or None)
    except VerificationExecutionError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Run {outcome.run_id}: {outcome.verdict} -> {outcome.result_path}")
