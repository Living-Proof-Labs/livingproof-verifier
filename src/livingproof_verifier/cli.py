# SPDX-License-Identifier: Apache-2.0
"""Click CLI for the livingproof verifier plugin (``livingproof verifier run``)."""

import os
import stat
from pathlib import Path

import click

from . import __version__
from .demo_distribution import demo_distribution
from .runner import (
    DEFAULT_ROBOT_CALL_TIMEOUT_S,
    MAX_ROBOT_CALL_TIMEOUT_S,
    PACKAGED_CONFIG_PREFIX,
    VerificationExecutionError,
    provenance_value,
    run_verification,
)

RUN_EPILOG = """\b
Example:
  livingproof verifier run --config verifier.json --output results/
  livingproof verifier run --config packaged:g1/walk-hallway --sim mujoco \\
    --evaluator evaluator.json --output results/

\b
--config accepts either a JSON configuration file path or a packaged robot scenario
reference (packaged:<robot>/<scenario>) resolved from installed
livingproof.robot_scenarios entry points (livingproof-robot 4.1.1+). Installed
versions are filled for trial.robot, trial.sim, and any unversioned evaluator package
entries; conflicting versions, missing entry points, or relative paths in a packaged
config exit 1 without writing a run folder. When a packaged config omits evaluators,
pass --evaluator (or LIVINGPROOF_VERIFIER_EVALUATOR). provenance.config_ref records
packaged:<robot>/<scenario> and provenance.config_sha256 hashes the resolved config.

\b
Every verifier option can also be set with its LIVINGPROOF_VERIFIER_* environment
variable (shown next to it; --github-output uses GITHUB_OUTPUT). A flag beats its
environment variable.
LIVINGPROOF_VERIFIER_EVALUATOR takes space-separated paths.

\b
Each entry in the config's evaluators list may reference an installed evaluator
package as {"package": "<name>"} or {"package": "<name>", "version": "<version>"}
(with optional "id" when a package bundles more than one descriptor), "<package>",
"<package>@<version>", a descriptor file {"descriptor": "<path>"}, or an inline
descriptor object. Packaged evaluators are resolved from installed package metadata
without importing the package, using livingproof-evaluator.json or a packaged
implementation descriptor; a missing package, version mismatch, missing descriptor,
or ambiguous multi-descriptor package without "id" is exit 1 and writes no run
folder.

\b
With --sim NAME (or trial.sim "<id>@<version>" in the config) the simulator is set up with the trial name, the config's optional
trial.world, the robot name and, unless --no-media, media_dir (trial.media_dir or a
fresh directory, whose new video files are recorded in the run); the robot is driven; the simulator runs; and it is
always stopped. trial.robot and trial.sim in the config name "<id>@<version>" (for
example "mock@4.0.9" or "unitree-g1@5.0.10"), checked against the installed package
version; a mismatch or missing version is exit 1 and writes no run folder. trial.world
{"id", "version"} without "document" is resolved from the installed livingproof-worlds
package and passed as {"spec", "sha256", "id", "version"} (an unknown id or version is
exit 1 before any simulator method runs). trial.world {"document": path} is read (the path is relative to the
config file, like the other configured paths) and passed as {"spec", "sha256"} of that
file's bytes. id and version are included only when the configuration names them, and then
they must match the document's id and content_version; a mismatch is exit 1 and no run
folder is written. The verifier does not download a world. The same value is passed
to every simulator, including mock. Observations are recorded as
observation/sim-observations.mcap and the run.json gains
provenance.simulator (name, distribution, version, entry_point).

\b
Inside a livingproof image, run.json also has provenance.image: {"version"} from
LIVINGPROOF_IMAGE_VERSION, plus "ref" and "digest" when LIVINGPROOF_IMAGE_REF holds a
digest-pinned reference (name:tag@sha256:...). Outside the image there is no
provenance.image.

\b
run.json also has provenance.packages: every installed livingproof* distribution as
{"distribution", "version", "source"}. source is "installed" for a distribution that
--installed-packages reports or that was installed from a file, URL or directory (its
metadata has direct_url.json), and "image" for every other one inside a livingproof image.
Outside an image every distribution is "installed". Requires livingproof-results 4.6.0 or
later.

\b
provenance.commit and provenance.ci_run_url come from --commit and --ci-run-url
(LIVINGPROOF_VERIFIER_COMMIT, LIVINGPROOF_VERIFIER_CI_RUN_URL), or else from the
config's provenance block, or else are null. Values are stripped, and an empty or
whitespace-only value at any level is unset, so the next level applies.

\b
--installed-packages PATH (LIVINGPROOF_VERIFIER_INSTALLED_PACKAGES) reads the JSON
file written by `livingproof install --json` and records provenance.installed_packages
(requires livingproof-results 4.5.0 or later). Empty or whitespace-only values leave it
unset and omitted from provenance; malformed files or entries lacking wheel/sha256 exit 1
before execution starts.

\b
With a robot and a simulator (--robot/--sim or trial.robot/trial.sim), trial.duration_s (a number, 0 < s <= 600) and the optional
trial.command (a JSON object) close the control loop when the simulator has
run_with_robot and the robot has model() and control(): the simulator is given the
robot and calls its control() every control period. Otherwise nothing changes.
A world document that declares boundaries locks the closed loop to that region: once
base_pose.position is no longer strictly inside it, the verifier ends the trial with
EndTrial and the trial file's end is mission-done (the scenario's exit edge) or
left-world (any other edge), instead of time_limit. boundary-check.json (role
x-boundary-check) records checked, undeclared (a world without a resolved document,
or a document that declares no boundaries: the verdict is
INCONCLUSIVE unless an evaluator fails) or not-applicable (no world at all, or an open
loop).
Evaluators declaring a live block (protocol livingproof-evaluator-live/1) stream each
control tick asynchronously over JSON Lines without blocking control(). With
trial.end_on_settled true (default), a can_end_trial grading evaluator's settled FAIL ends
the trial early as verdict-settled; replay then verifies determinism and writes live.json
(role live-record), grading any live/replay disagreement INCONCLUSIVE with both raw
outputs preserved.
The recorded manifest's trial.outcome is PASS for a completed or ended loop and ERROR
for an execution error. An open-loop simulator trial (no closed loop) is PASS when run()
returns. trial.outcome is how the trial executed, not the grade: the run.json verdict
is the overall result. A simulator trial that started (run or run_with_robot was
called) and then failed (run or control() raising or timing out, a wrong control()
call count, a bad return, or stop() failing) is exit 1, but the run
folder is still written: verdict INCONCLUSIVE, trial.outcome ERROR, and stop.json
(role stop-record in run.json) holding the error.

\b
With a scenario (--scenario, or trial.scenario in the config), the verifier resolves its
limits before any robot or simulator starts, from the installed spec for that scenario
revision, the trial.world document (from trial.world.document or installed
livingproof-worlds) and the robot and configuration profiles (from the installed robot
package named by trial.robot and trial.configuration, or from explicit trial.robot_profile
and trial.configuration_profile files).
The recorded evidence manifest gains scenario, parameters (every resolved input, limit and
precondition) and the world's id, version and sha256. trial.duration_s defaults to the
spec's time limit and trial.command to its command (for a constant velocity,
{"velocity_command": [forward, sideways, turn rate]}); a value in the config wins. An
unknown scenario or revision, a missing or mismatched document, an unknown world id or
version, a missing configuration name or robot package, or an input the spec cannot
resolve is exit 1 and nothing is written.
Explicit profile paths continue to work; the verifier does not download a spec, world or
profile. When a scenario omits command or lists scenario_supported in preconditions and an
installed robot package is selected, its bundled manifest.json (livingproof-robot-manifest/0.1)
is checked before importing or calling the robot, simulator, or any evaluator; an absent
manifest, missing scenarios list, or unlisted scenario id exits 0 with verdict UNSUPPORTED
and records the unmet scenario_supported precondition without running any trial.

\b
--robot-timeout SECONDS bounds each robot call: capabilities(), observe(), and, when
the loop is closed, model() and control(). The default is 60. The value must be
greater than 0 and at most 600. SystemExit from a call, or a call that is still
running when the limit is reached, is exit 1 with a message naming the robot and
the call. apply() is not called.

\b
--github-output PATH (GITHUB_OUTPUT) appends run_json, run_id, and verdict as GitHub
Actions step outputs whenever a run folder is written, on both exit 0 and a recorded
ERROR exit 1. Nothing is written when no run folder is recorded. Empty or
whitespace-only values are unset.

\b
Exit codes:
  0  The run completed and its run folder was written (verdict PASS, FAIL, INCONCLUSIVE or
     UNSUPPORTED).
  1  The run could not execute; no --result-file was written, and no run folder
     either, except for a simulator trial that started and failed (its trial is
     recorded as ERROR, see above, and --github-output / GITHUB_OUTPUT still receives
     its step outputs). This
     includes a malformed, unknown, version-mismatched, or unresolvable evaluator
     reference (such as a package missing its descriptor or needing "id"), an unknown
     --robot or --sim name (the message lists the installed
     ones), a malformed, unknown, or version-mismatched robot or simulator
     reference (from trial.robot, trial.sim, --robot, or --sim), a missing or
     unknown trial.configuration or missing bundled robot profiles, a malformed or
     schema-invalid robot manifest.json, an invalid
     trial.world (including a missing world document, an unknown world id or version,
     or an id or version that does not match that document), an invalid trial.duration_s
     or trial.command, a scenario that cannot be resolved, an invalid --robot-timeout, a missing
     or invalid --installed-packages manifest, a robot call that raises
     SystemExit or exceeds --robot-timeout, a robot whose control() raises (the
     message names the robot and the tick), and a simulator whose setup, run or
     stop fails.
  2  Usage error, such as a missing required option.
"""

ENV_PREFIX = "LIVINGPROOF_VERIFIER_"
GITHUB_OUTPUT_ENV = "GITHUB_OUTPUT"


class _SpaceSeparatedPath(click.Path):
    """A path type whose environment variable splits on whitespace, not os.pathsep."""

    envvar_list_splitter = None


class _ConfigRefType(click.ParamType):
    """Accept a packaged:<robot>/<scenario> reference or an existing config file path."""

    name = "path"

    def __init__(self) -> None:
        self._path_type = click.Path(exists=True, dir_okay=False, path_type=Path)

    def convert(
        self,
        value: str | Path,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> Path | str:
        if isinstance(value, str) and value.startswith(PACKAGED_CONFIG_PREFIX):
            return value
        return self._path_type.convert(value, param, ctx)


def _write_result_file(path: Path, run_json: Path, run_id: str, verdict: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"run_json={run_json}\nrun_id={run_id}\nverdict={verdict}\n", encoding="utf-8")


def _format_step_output(key: str, value: str) -> str:
    if "\n" not in value and "\r" not in value:
        return f"{key}={value}\n"
    delimiter = "__LIVINGPROOF_OUTPUT_EOF__"
    while delimiter in value:
        delimiter += "_"
    return f"{key}<<{delimiter}\n{value}\n{delimiter}\n"


def _write_github_output(path: Path, run_json: Path, run_id: str, verdict: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        (
            _format_step_output("run_json", str(run_json)),
            _format_step_output("run_id", run_id),
            _format_step_output("verdict", verdict),
        )
    ).encode("utf-8")
    if path.exists() and not stat.S_ISREG(path.stat().st_mode):
        with path.open("ab") as handle:
            handle.write(payload)
        return
    with path.open("a+b") as handle:
        if stat.S_ISREG(os.fstat(handle.fileno()).st_mode) and handle.seek(0, os.SEEK_END) > 0:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                handle.seek(0, os.SEEK_END)
                handle.write(b"\n")
        handle.write(payload)


@click.group(name="verifier")
@click.version_option(version=__version__, prog_name="livingproof-verifier")
def verify():
    """Run configured robot trials and write versioned verification results."""


@verify.command("run", epilog=RUN_EPILOG)
@click.option(
    "--config",
    "config_path",
    envvar=ENV_PREFIX + "CONFIG",
    show_envvar=True,
    required=True,
    type=_ConfigRefType(),
    help="Path to the verification run configuration JSON, or packaged:<robot>/<scenario> to "
    "resolve a config from installed livingproof.robot_scenarios entry points with installed "
    "versions filled for trial.robot, trial.sim, and unversioned evaluator packages. For file "
    "configs, the inline flags below override it; for packaged configs, --robot, --sim, and "
    "--scenario must match when set, and --evaluator replaces evaluators.",
)
@click.option(
    "--output",
    "output_dir",
    envvar=ENV_PREFIX + "OUTPUT",
    show_envvar=True,
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Results folder. The run is written as runs/<id>/ (run.json plus its files) and the "
    "derived index.json is updated.",
)
@click.option(
    "--evaluator",
    "evaluators",
    envvar=ENV_PREFIX + "EVALUATOR",
    show_envvar=True,
    multiple=True,
    type=_SpaceSeparatedPath(exists=True, dir_okay=False, path_type=Path),
    help="Evaluator descriptor JSON. Repeatable. When given, replaces the config's evaluators.",
)
@click.option(
    "--scenario",
    envvar=ENV_PREFIX + "SCENARIO",
    show_envvar=True,
    metavar="ID@REVISION",
    help="Scenario to run, such as walk-hallway@0.1.0 (or the config's trial.scenario). Its "
    "limits are resolved from the installed scenario spec, the trial.world document (from "
    "trial.world.document or installed livingproof-worlds), and the "
    "robot and configuration profiles (from trial.robot and trial.configuration, or explicit "
    "trial.robot_profile and trial.configuration_profile files), and recorded in the run's "
    "evidence manifest. They also give trial.duration_s (the time limit) and trial.command "
    "unless the config sets them.",
)
@click.option(
    "--robot",
    envvar=ENV_PREFIX + "ROBOT",
    show_envvar=True,
    metavar="NAME",
    help="Robot to drive, by installed name or id@version (overrides trial.robot). Resolved "
    "through livingproof-robot's load_robot; mock is built in. Stripped; an empty or "
    "whitespace-only value is unset, so the environment variable, then trial.robot, applies. "
    "When a robot runs, run.json records provenance.robot: its name and, when its "
    "livingproof.robots entry point is installed, the distribution, version and entry_point.",
)
@click.option(
    "--robot-timeout",
    "robot_timeout_s",
    envvar=ENV_PREFIX + "ROBOT_TIMEOUT",
    show_envvar=True,
    show_default=True,
    type=float,
    default=DEFAULT_ROBOT_CALL_TIMEOUT_S,
    metavar="SECONDS",
    help="Robot call timeout, in seconds, for capabilities(), observe(), model(), and "
    f"control(). Greater than 0 and at most {MAX_ROBOT_CALL_TIMEOUT_S:g}. A call that "
    "raises SystemExit, or that is still running when the limit is reached, fails the run.",
)
@click.option(
    "--sim",
    envvar=ENV_PREFIX + "SIM",
    show_envvar=True,
    metavar="NAME",
    help="Simulator to run the trial in, by installed name or id@version (overrides trial.sim). "
    "Resolved through livingproof-sim's load_sim; mock is built in. Optional with no default; "
    "stripped; an empty or whitespace-only value is unset, so the environment variable, then "
    "trial.sim, applies.",
)
@click.option(
    "--media/--no-media",
    envvar=ENV_PREFIX + "MEDIA",
    show_envvar=True,
    default=True,
    show_default=True,
    help="Ask the simulator for trial media, such as a screencast, and record what it "
    "writes in the run (video/). On by default; --no-media turns it off. "
    "The simulator gets trial.media_dir, or a fresh directory when none is configured.",
)
@click.option(
    "--commit",
    envvar=ENV_PREFIX + "COMMIT",
    show_envvar=True,
    metavar="SHA",
    help="Commit the run was made from, recorded as run.json provenance.commit. Overrides "
    "the config's provenance.commit. Stripped; an empty or whitespace-only value is unset, so "
    "the environment variable, then the config, applies.",
)
@click.option(
    "--ci-run-url",
    "ci_run_url",
    envvar=ENV_PREFIX + "CI_RUN_URL",
    show_envvar=True,
    metavar="URL",
    help="URL of the CI run, recorded as run.json provenance.ci_run_url. Overrides the "
    "config's provenance.ci_run_url. Stripped; an empty or whitespace-only value is unset, so "
    "the environment variable, then the config, applies.",
)
@click.option(
    "--installed-packages",
    "installed_packages",
    envvar=ENV_PREFIX + "INSTALLED_PACKAGES",
    show_envvar=True,
    type=str,
    metavar="PATH",
    help="Path to the JSON output of `livingproof install --json`, recorded as run.json "
    "provenance.installed_packages. An empty or whitespace-only value is unset, so the "
    "environment variable applies.",
)
@click.option(
    "--result-file",
    "result_file",
    envvar=ENV_PREFIX + "RESULT_FILE",
    show_envvar=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="On a completed run, also write KEY=VALUE lines (run_json, run_id, verdict) here, "
    "so CI can read the run.json path and verdict without parsing stdout.",
)
@click.option(
    "--github-output",
    "github_output",
    envvar=GITHUB_OUTPUT_ENV,
    show_envvar=True,
    type=str,
    metavar="PATH",
    help="Append GitHub Actions step outputs (run_json, run_id, verdict) here whenever a "
    "run is recorded, including a non-zero exit whose trial was recorded as ERROR. An empty "
    "or whitespace-only value is unset, so the environment variable applies.",
)
def run_command(
    config_path: Path | str,
    output_dir: Path,
    evaluators: tuple[Path, ...],
    scenario: str | None,
    robot: str | None,
    robot_timeout_s: float,
    sim: str | None,
    media: bool,
    commit: str | None,
    ci_run_url: str | None,
    installed_packages: str | None,
    result_file: Path | None,
    github_output: str | None,
):
    """Run the configured trial and evaluators and write one run folder under --output.

    Inline flags win over the config file.
    """
    github_output_value = provenance_value(
        github_output,
        os.environ.get(GITHUB_OUTPUT_ENV),
    )
    github_output_path = Path(github_output_value) if github_output_value is not None else None
    if (
        github_output_path is not None
        and github_output_path.exists()
        and github_output_path.is_dir()
    ):
        raise click.ClickException(
            f"GitHub output path is a directory: {github_output_path}. "
            "Pass a file path via --github-output or GITHUB_OUTPUT."
        )
    if result_file is not None:
        result_file.unlink(missing_ok=True)
    installed_packages_value = provenance_value(
        installed_packages,
        os.environ.get(ENV_PREFIX + "INSTALLED_PACKAGES"),
    )
    installed_packages_path = (
        Path(installed_packages_value) if installed_packages_value is not None else None
    )
    try:
        outcome = run_verification(
            config_path,
            output_dir,
            evaluators=list(evaluators) or None,
            robot=provenance_value(robot, os.environ.get(ENV_PREFIX + "ROBOT")),
            sim=provenance_value(sim, os.environ.get(ENV_PREFIX + "SIM")),
            robot_timeout_s=robot_timeout_s,
            media=media,
            scenario=scenario,
            # An empty or whitespace-only flag is unset, so its environment variable applies.
            commit=provenance_value(commit, os.environ.get(ENV_PREFIX + "COMMIT")),
            ci_run_url=provenance_value(ci_run_url, os.environ.get(ENV_PREFIX + "CI_RUN_URL")),
            installed_packages=installed_packages_path,
        )
    except VerificationExecutionError as exc:
        message = str(exc)
        if exc.outcome is not None and github_output_path is not None:
            try:
                _write_github_output(
                    github_output_path,
                    exc.outcome.result_path,
                    exc.outcome.run_id,
                    exc.outcome.verdict,
                )
            except OSError as write_exc:
                message = f"{message}; cannot write GitHub output {github_output_path}: {write_exc}"
        raise click.ClickException(message) from exc
    if github_output_path is not None:
        try:
            _write_github_output(
                github_output_path, outcome.result_path, outcome.run_id, outcome.verdict
            )
        except OSError as exc:
            raise click.ClickException(
                f"Cannot write GitHub output {github_output_path}: {exc}"
            ) from exc
    if result_file is not None:
        _write_result_file(result_file, outcome.result_path, outcome.run_id, outcome.verdict)
    if outcome.verdict == "UNSUPPORTED":
        for entry in outcome.result.get("preconditions") or ():
            if (
                isinstance(entry, dict)
                and entry.get("required", True)
                and entry.get("met") is False
            ):
                detail = entry.get("detail")
                suffix = f": {detail}" if detail else ""
                click.echo(
                    f"UNSUPPORTED: precondition {entry['name']} unmet{suffix}; no trials run"
                )
    click.echo(f"Run {outcome.run_id}: {outcome.verdict} -> {outcome.result_path}")


@verify.command("update-evaluator")
@click.option(
    "--run",
    "previous",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Verified predecessor run folder.",
)
@click.option(
    "--bundle",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON index of new evaluator results and their files.",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="New folder for the verified successor.",
)
def update_evaluator_command(previous: Path, bundle: Path, output: Path) -> None:
    """Record evaluator results without running a trial or changing its grade."""
    from .update_evaluator import update_evaluators

    try:
        run = update_evaluators(previous, bundle, output)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Run {run.id} revision {run.manifest['revision']} -> {output}")


@verify.command("grade-revision")
@click.option(
    "--run",
    "previous",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Verified predecessor run folder.",
)
@click.option(
    "--bundle",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON index of new evaluator results and their files.",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="New folder for the verified, graded successor.",
)
def grade_revision_command(previous: Path, bundle: Path, output: Path) -> None:
    """Record evaluator results in a new revision and grade approved grading reviews."""
    from .update_evaluator import grade_revision

    try:
        run = grade_revision(previous, bundle, output)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"Run {run.id} revision {run.manifest['revision']} {run.manifest['verdict']} -> {output}"
    )


verify.add_command(demo_distribution)
