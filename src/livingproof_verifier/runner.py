# SPDX-License-Identifier: Apache-2.0
"""Coordinate declared evaluators on a configured trial and write one run folder via results."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from livingproof_results import ROLE_OBSERVATION, Artifact, RunWriter, save_run
from livingproof_robot import (
    Robot,
    RobotCapability,
    RobotObservation,
    RobotResolutionError,
    load_robot,
)
from mcap.writer import Writer

from . import __version__
from .uuidv7 import uuid7

CONFIG_FORMAT = "livingproof-verifier-config/1.0.0"
ROLE_EVALUATOR_RESULT = "evaluator-result"
ROLE_EVALUATOR_OUTPUT = "evaluator-output"
ROLE_THRESHOLDS = "thresholds"
ROLE_EVIDENCE_MANIFEST = "evidence-manifest"
THRESHOLDS_FILE = "thresholds.json"


class VerificationExecutionError(RuntimeError):
    """Raised when a verification run cannot execute (distinct from a recorded FAIL)."""


@dataclass(frozen=True)
class RunOutcome:
    run_id: str
    verdict: str
    result_path: Path
    result: dict[str, Any]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _add(writer: RunWriter, source: Path, role: str, **kwargs: Any) -> Artifact:
    try:
        return writer.add_file(source, role, **kwargs)
    except (OSError, ValueError) as exc:
        raise VerificationExecutionError(
            f"Cannot record {source.name!r} as {role!r}: {exc}"
        ) from exc


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise VerificationExecutionError(f"Cannot read {label} at {path}: {exc}") from exc
    except ValueError as exc:
        raise VerificationExecutionError(f"Invalid JSON in {label} at {path}: {exc}") from exc


def _resolve_path(base_dir: Path, raw: str, label: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise VerificationExecutionError(f"{label} must be a non-empty path string.")
    path = Path(raw)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def _load_evaluator_spec(entry: Any, base_dir: Path) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise VerificationExecutionError("Each evaluator entry must be a JSON object.")
    if "descriptor" in entry:
        desc_path = _resolve_path(base_dir, entry["descriptor"], "evaluator.descriptor")
        if not desc_path.is_file():
            raise VerificationExecutionError(f"Evaluator descriptor not found: {desc_path}")
        spec = _load_json(desc_path, "evaluator descriptor")
        if not isinstance(spec, dict):
            raise VerificationExecutionError("Evaluator descriptor must be a JSON object.")
    else:
        spec = entry

    eval_id = spec.get("id")
    if not isinstance(eval_id, str) or not eval_id:
        raise VerificationExecutionError("Evaluator descriptor requires a non-empty 'id'.")

    grading = spec.get("grading", "none")
    if grading not in ("robot", "none"):
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' has invalid grading '{grading}'; expected 'robot' or 'none'."
        )

    entrypoint = spec.get("entrypoint")
    if not isinstance(entrypoint, dict) or not isinstance(entrypoint.get("module"), str):
        raise VerificationExecutionError(f"Evaluator '{eval_id}' requires entrypoint.module.")

    arguments = spec.get("arguments")
    if not isinstance(arguments, list):
        raise VerificationExecutionError(f"Evaluator '{eval_id}' requires an arguments list.")

    exit_codes = spec.get("exit_codes")
    if not isinstance(exit_codes, dict) or exit_codes.get("0") != "result":
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' exit_codes must map '0' to 'result'."
        )

    return spec


def _expand_arguments(
    arguments: list[Any],
    variables: dict[str, str | None],
    eval_id: str,
) -> list[str]:
    expanded: list[str] = []
    for item in arguments:
        if isinstance(item, str):
            expanded.append(_format_arg(item, variables, eval_id))
        elif isinstance(item, dict) and "if" in item and "then" in item:
            cond = item["if"]
            then_items = item["then"]
            if not isinstance(cond, str) or not isinstance(then_items, list):
                raise VerificationExecutionError(
                    f"Evaluator '{eval_id}' has malformed conditional argument."
                )
            if variables.get(cond) is not None:
                for sub in then_items:
                    if not isinstance(sub, str):
                        raise VerificationExecutionError(
                            f"Evaluator '{eval_id}' conditional 'then' items must be strings."
                        )
                    expanded.append(_format_arg(sub, variables, eval_id))
        else:
            raise VerificationExecutionError(
                f"Evaluator '{eval_id}' has unsupported argument entry: {item!r}"
            )
    return expanded


def _format_arg(template: str, variables: dict[str, str | None], eval_id: str) -> str:
    result = template
    for key, value in variables.items():
        token = "{" + key + "}"
        if token in result:
            if value is None:
                raise VerificationExecutionError(
                    f"Evaluator '{eval_id}' requires '{key}', which is not configured."
                )
            result = result.replace(token, value)
    return result


def _extract_verdict(payload: dict[str, Any]) -> str:
    for key in ("verdict", "conclusion", "outcome", "status"):
        val = payload.get(key)
        if isinstance(val, str):
            upper = val.upper()
            if upper in ("PASS", "FAIL", "INCONCLUSIVE"):
                return upper
    for section_key in ("scenario", "integrity"):
        section = payload.get(section_key)
        if isinstance(section, dict):
            for key in ("conclusion", "verdict", "outcome", "status"):
                val = section.get(key)
                if isinstance(val, str):
                    upper = val.upper()
                    if upper in ("PASS", "FAIL", "INCONCLUSIVE"):
                        return upper
    return "INCONCLUSIVE"


def _extract_evaluator_version(payload: dict[str, Any]) -> str:
    evaluator = payload.get("evaluator")
    if isinstance(evaluator, dict) and isinstance(evaluator.get("version"), str):
        return evaluator["version"]
    return "unknown"


def _aggregate_verdict(verdicts: list[str]) -> str:
    if not verdicts:
        return "INCONCLUSIVE"
    if any(v == "FAIL" for v in verdicts):
        return "FAIL"
    if any(v == "INCONCLUSIVE" for v in verdicts):
        return "INCONCLUSIVE"
    if all(v == "PASS" for v in verdicts):
        return "PASS"
    return "INCONCLUSIVE"


def _resolve_robot(name: str) -> Robot:
    try:
        return load_robot(name)
    except RobotResolutionError as exc:
        raise VerificationExecutionError(f"Cannot resolve robot {name!r}: {exc}") from exc


def _drive_robot(robot: Robot, name: str) -> RobotObservation:
    """Drive ``robot`` through the contract: capabilities once, then observe once.

    ``apply`` is not called; scenario inputs do not exist yet. The caller records
    the returned observation.
    """
    try:
        capabilities = robot.capabilities()
    except Exception as exc:
        raise VerificationExecutionError(f"Robot {name!r} capabilities() failed: {exc}") from exc
    if not isinstance(capabilities, list) or not all(
        isinstance(item, RobotCapability) for item in capabilities
    ):
        raise VerificationExecutionError(
            f"Robot {name!r} capabilities() did not return a list of RobotCapability "
            f"(got {type(capabilities).__name__})."
        )
    try:
        observation = robot.observe()
    except Exception as exc:
        raise VerificationExecutionError(f"Robot {name!r} observe() failed: {exc}") from exc
    if not isinstance(observation, RobotObservation):
        raise VerificationExecutionError(
            f"Robot {name!r} observe() did not return a RobotObservation "
            f"(got {type(observation).__name__})."
        )
    return observation


# MCAP log_time is an unsigned 64-bit nanosecond count.
_NS_PER_S = 1_000_000_000
_UINT64_MAX_NS = (1 << 64) - 1


def _observation_time_ns(time_s: float) -> int:
    """Return ``time_s`` as a uint64 nanosecond count.

    Raises ValueError when ``time_s`` is not a finite, non-negative number of
    seconds, or the nanosecond count does not fit in an unsigned 64-bit integer.
    """
    if (
        isinstance(time_s, bool)
        or not isinstance(time_s, (int, float))
        or not math.isfinite(time_s)
    ):
        raise ValueError(f"time_s must be a finite number of seconds, got {time_s!r}.")
    if time_s < 0:
        raise ValueError(f"time_s must be >= 0 seconds, got {time_s!r}.")
    try:
        stamped = round(time_s * _NS_PER_S)
    except OverflowError as exc:
        raise ValueError(f"time_s {time_s!r} is outside the uint64 nanosecond range.") from exc
    if stamped > _UINT64_MAX_NS:
        raise ValueError(
            f"time_s {time_s!r} is outside the uint64 nanosecond range (0 .. {_UINT64_MAX_NS} ns)."
        )
    return stamped


def _observation_payload(observation: RobotObservation) -> bytes:
    """Encode one observation as strict JSON. NaN and inf are refused."""
    try:
        return json.dumps(
            {"time_s": observation.time_s, "values": observation.values},
            allow_nan=False,
        ).encode()
    except ValueError as exc:
        raise ValueError(f"observation values are not strict JSON: {exc}") from exc


def _write_observation_mcap(observations: list[RobotObservation], path: Path) -> Path:
    """Write each observation as one JSON message in an MCAP file at ``path``.

    One schema (``jsonschema``) and one channel (``/robot/observation``, JSON).
    ``log_time`` and ``publish_time`` are ``time_s`` in nanoseconds, so the file
    does not depend on the wall clock. Times and payloads are checked before
    any byte is written.
    """
    prepared = [
        (_observation_time_ns(item.time_s), _observation_payload(item)) for item in observations
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    schema = json.dumps(
        {
            "type": "object",
            "properties": {
                "time_s": {"type": "number"},
                "values": {"type": "object"},
            },
            "required": ["time_s", "values"],
        }
    ).encode()
    with path.open("wb") as handle:
        writer = Writer(handle)
        writer.start()
        schema_id = writer.register_schema(
            name="livingproof.RobotObservation",
            encoding="jsonschema",
            data=schema,
        )
        channel_id = writer.register_channel(
            topic="/robot/observation",
            message_encoding="json",
            schema_id=schema_id,
        )
        for stamped, data in prepared:
            writer.add_message(
                channel_id=channel_id,
                log_time=stamped,
                publish_time=stamped,
                data=data,
            )
        writer.finish()
    return path


def run_verification(
    config_path: Path,
    output_dir: Path,
    evaluators: list[Path] | None = None,
    robot: str | None = None,
) -> RunOutcome:
    """Execute the configured trial and evaluators and write one run folder.

    The run is written through ``livingproof-results`` as ``<output>/runs/<id>/run.json`` plus
    its files, and ``<output>/index.json`` is updated.

    ``evaluators``, when given, are descriptor paths that replace the config's evaluators.
    ``robot``, when a non-empty name, is resolved and driven before anything is written,
    and what ``observe()`` returns is recorded as one MCAP observation for the trial.
    An empty string selects no robot and records nothing.
    """
    config_file = config_path.resolve()
    config = _load_json(config_file, "configuration")
    if not isinstance(config, dict):
        raise VerificationExecutionError("Configuration must be a JSON object.")
    if config.get("format") != CONFIG_FORMAT:
        raise VerificationExecutionError(
            f"Unsupported configuration format {config.get('format')!r}; expected {CONFIG_FORMAT!r}."
        )

    trial = config.get("trial")
    if not isinstance(trial, dict):
        raise VerificationExecutionError("Configuration requires a 'trial' object.")
    trial_name = trial.get("name")
    if not isinstance(trial_name, str) or not trial_name:
        raise VerificationExecutionError("Configuration 'trial.name' must be a non-empty string.")

    base_dir = config_file.parent
    manifest_raw = trial.get("evidence_manifest")
    manifest_path = _resolve_path(base_dir, manifest_raw, "trial.evidence_manifest")
    if not manifest_path.is_file():
        raise VerificationExecutionError(f"Evidence manifest not found: {manifest_path}")
    _load_json(manifest_path, "evidence manifest")

    optional_paths: dict[str, str | None] = {
        "media_dir": None,
        "thresholds": None,
        "specs_root": None,
        "worlds_root": None,
    }
    for opt_key in tuple(optional_paths):
        if opt_key in trial and trial[opt_key] is not None:
            resolved = _resolve_path(base_dir, trial[opt_key], f"trial.{opt_key}")
            if not resolved.exists():
                raise VerificationExecutionError(f"Configured {opt_key} not found: {resolved}")
            optional_paths[opt_key] = str(resolved)

    raw_evaluators = config.get("evaluators")
    if evaluators:
        raw_evaluators = [{"descriptor": str(Path(p).resolve())} for p in evaluators]
    if not isinstance(raw_evaluators, list) or not raw_evaluators:
        raise VerificationExecutionError("Configuration requires at least one evaluator.")

    specs = [_load_evaluator_spec(entry, base_dir) for entry in raw_evaluators]
    robot_graders = [s["id"] for s in specs if s.get("grading") == "robot"]
    if len(robot_graders) > 1:
        raise VerificationExecutionError(
            "At most one evaluator may grade the robot; found: " + ", ".join(robot_graders)
        )

    # Empty is unset. verify-action always exports LIVINGPROOF_VERIFIER_ROBOT, often
    # as "", and Click does not promise one handling of that value. Drive before
    # any write; record the observation with the trial once the writer exists.
    observation: RobotObservation | None = None
    if robot is not None and robot != "":
        observation = _drive_robot(_resolve_robot(robot), robot)

    output_root = output_dir.resolve()

    run_id = uuid7()
    started_at = _utc_now()
    evaluator_records: list[dict[str, Any]] = []
    verdicts: list[str] = []

    with tempfile.TemporaryDirectory(prefix="livingproof-verifier-") as scratch_name:
        scratch = Path(scratch_name)
        writer = RunWriter(scratch / "run", run_id=run_id)
        _add(writer, manifest_path, ROLE_EVIDENCE_MANIFEST, trial=trial_name)
        if observation is not None:
            mcap_path = scratch / "observations" / trial_name / "observations.mcap"
            try:
                recorded = _write_observation_mcap([observation], mcap_path)
            except (OSError, ValueError, TypeError) as exc:
                raise VerificationExecutionError(
                    f"Cannot record robot {robot!r} observation for trial {trial_name!r}: {exc}"
                ) from exc
            _add(writer, recorded, ROLE_OBSERVATION, trial=trial_name)

        for position, spec in enumerate(specs):
            eval_id = spec["id"]
            module = spec["entrypoint"]["module"]
            work_dir = scratch / "evaluators" / str(position)
            result_file = work_dir / "result.json"
            result_subdir = work_dir / "out"
            result_subdir.mkdir(parents=True)

            variables: dict[str, str | None] = {
                "evidence_manifest": str(manifest_path),
                "result": str(result_file),
                "result_dir": str(result_subdir),
                **optional_paths,
            }
            cmd_args = _expand_arguments(spec["arguments"], variables, eval_id)
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", module, *cmd_args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError as exc:
                raise VerificationExecutionError(
                    f"Failed to launch evaluator '{eval_id}' ({module}): {exc}"
                ) from exc

            exit_meaning = spec["exit_codes"].get(str(proc.returncode))
            if exit_meaning != "result":
                detail = (proc.stderr or proc.stdout).strip()
                suffix = f": {detail}" if detail else ""
                if exit_meaning == "refused":
                    raise VerificationExecutionError(
                        f"Evaluator '{eval_id}' refused inputs (exit {proc.returncode}){suffix}"
                    )
                raise VerificationExecutionError(
                    f"Evaluator '{eval_id}' failed to execute (exit {proc.returncode}){suffix}"
                )

            # Symlinks are never followed: their targets did not come from the evaluator's
            # output, so the run is refused before anything is copied into it. That includes
            # the folders themselves: {result_dir}, or the folder holding {result}, replaced
            # by a link.
            for folder in (work_dir.parent, work_dir, result_subdir):
                if folder.is_symlink():
                    name = "{result_dir}" if folder == result_subdir else "the {result} folder"
                    raise VerificationExecutionError(
                        f"Evaluator '{eval_id}' replaced {name} with a symlink, "
                        "which is not followed."
                    )
            links = [p for p in (result_file, *result_subdir.rglob("*")) if p.is_symlink()]
            if links:
                names = ", ".join(
                    "{result}" if p == result_file else p.relative_to(result_subdir).as_posix()
                    for p in links
                )
                raise VerificationExecutionError(
                    f"Evaluator '{eval_id}' left symlinks in its output, which are not followed: "
                    f"{names}"
                )

            # (file, trial) pairs: a single {result} file is the evaluator's result for this
            # trial; JSON files in {result_dir} are one result per evaluator trial (file stem).
            result_sources: list[tuple[Path, str]] = []
            if result_file.is_file():
                result_sources = [(result_file, trial_name)]
            else:
                result_sources = [
                    (path, path.stem)
                    for path in sorted(result_subdir.glob("*.json"))
                    if path.name != THRESHOLDS_FILE
                ]
            if not result_sources:
                raise VerificationExecutionError(
                    f"Evaluator '{eval_id}' exited 0 but wrote no result JSON."
                )

            eval_verdicts: list[str] = []
            eval_version = "unknown"
            eval_format = spec.get("result", "unknown")
            artifacts: list[Artifact] = []
            for path, result_trial in result_sources:
                payload = _load_json(path, f"evaluator '{eval_id}' result")
                if not isinstance(payload, dict):
                    raise VerificationExecutionError(
                        f"Evaluator '{eval_id}' result at {path} must be a JSON object."
                    )
                eval_verdicts.append(_extract_verdict(payload))
                if eval_version == "unknown":
                    eval_version = _extract_evaluator_version(payload)
                if isinstance(payload.get("format"), str):
                    eval_format = payload["format"]
                artifacts.append(
                    _add(
                        writer,
                        path,
                        ROLE_EVALUATOR_RESULT,
                        evaluator=eval_id,
                        trial=result_trial,
                    )
                )

            recorded = {path for path, _ in result_sources}
            for extra in sorted(p for p in result_subdir.rglob("*") if p.is_file()):
                if extra in recorded:
                    continue
                relative = extra.relative_to(result_subdir).as_posix()
                if relative == THRESHOLDS_FILE:
                    artifacts.append(_add(writer, extra, ROLE_THRESHOLDS, evaluator=eval_id))
                else:
                    artifacts.append(
                        _add(
                            writer,
                            extra,
                            ROLE_EVALUATOR_OUTPUT,
                            evaluator=eval_id,
                            dest=f"evaluators/{eval_id}/output/{relative}",
                        )
                    )

            combined_eval_verdict = _aggregate_verdict(eval_verdicts)
            verdicts.append(combined_eval_verdict)
            evaluator_records.append(
                {
                    "id": eval_id,
                    "version": eval_version,
                    "grading": spec.get("grading", "none"),
                    "verdict": combined_eval_verdict,
                    "result_format": eval_format,
                    "artifacts": [artifact.id for artifact in artifacts],
                }
            )

        completed_at = _utc_now()
        overall_verdict = _aggregate_verdict(verdicts)

        provenance_cfg = config.get("provenance")
        if provenance_cfg is not None and not isinstance(provenance_cfg, dict):
            raise VerificationExecutionError("Configuration 'provenance' must be an object.")
        provenance_cfg = provenance_cfg or {}

        for record in evaluator_records:
            writer.add_evaluator(
                record["id"],
                version=record["version"],
                grading=record["grading"],
                verdict=record["verdict"],
                result_format=record["result_format"],
                artifacts=record["artifacts"],
            )
        try:
            writer.finish(
                trial=trial_name,
                verdict=overall_verdict,
                started_at=started_at,
                provenance={
                    "verifier_version": __version__,
                    "config_ref": config_file.name,
                    "config_sha256": _sha256_file(config_file),
                    "commit": provenance_cfg.get("commit"),
                    "completed_at": completed_at,
                    "ci_run_url": provenance_cfg.get("ci_run_url"),
                },
            )
            stored = save_run(output_root, scratch / "run")
        except (OSError, ValueError) as exc:
            raise VerificationExecutionError(f"Cannot write the run result: {exc}") from exc

    result_path = stored / "run.json"
    run_result = json.loads(result_path.read_text(encoding="utf-8"))
    return RunOutcome(
        run_id=run_id, verdict=overall_verdict, result_path=result_path, result=run_result
    )
