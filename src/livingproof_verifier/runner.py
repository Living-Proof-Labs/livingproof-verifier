# SPDX-License-Identifier: Apache-2.0
"""Coordinate declared evaluators on a configured trial and write one versioned run result."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .uuidv7 import uuid7

CONFIG_FORMAT = "livingproof-verifier-config/1.0.0"
RESULT_FORMAT = "livingproof-run-result/1.0.0"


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


def run_verification(
    config_path: Path,
    output_dir: Path,
    evaluators: list[Path] | None = None,
) -> RunOutcome:
    """Execute the configured trial and evaluators and write one versioned run result.

    ``evaluators``, when given, are descriptor paths that replace the config's evaluators.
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

    output_root = output_dir.resolve()
    eval_results_dir = output_root / "evaluator-results"
    eval_results_dir.mkdir(parents=True, exist_ok=True)

    run_id = uuid7()
    started_at = _utc_now()
    evaluator_records: list[dict[str, Any]] = []
    verdicts: list[str] = []

    for spec in specs:
        eval_id = spec["id"]
        module = spec["entrypoint"]["module"]
        result_file = eval_results_dir / f"{eval_id}.json"
        result_subdir = eval_results_dir / eval_id
        result_subdir.mkdir(parents=True, exist_ok=True)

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

        written_files: list[Path] = []
        if result_file.is_file():
            written_files = [result_file]
        else:
            candidates = sorted(
                p for p in result_subdir.glob("*.json") if p.name != "thresholds.json"
            )
            written_files = candidates

        if not written_files:
            raise VerificationExecutionError(
                f"Evaluator '{eval_id}' exited 0 but wrote no result JSON."
            )

        eval_verdicts: list[str] = []
        eval_version = "unknown"
        eval_format = spec.get("result", "unknown")
        result_refs: list[dict[str, str]] = []
        for path in written_files:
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
            result_refs.append(
                {
                    "path": path.relative_to(output_root).as_posix(),
                    "sha256": _sha256_file(path),
                }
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
                "result_refs": result_refs,
            }
        )

    completed_at = _utc_now()
    overall_verdict = _aggregate_verdict(verdicts)

    provenance_cfg = config.get("provenance")
    if provenance_cfg is not None and not isinstance(provenance_cfg, dict):
        raise VerificationExecutionError("Configuration 'provenance' must be an object.")
    provenance_cfg = provenance_cfg or {}

    try:
        manifest_rel = manifest_path.relative_to(base_dir).as_posix()
    except ValueError:
        manifest_rel = manifest_path.name

    run_result: dict[str, Any] = {
        "format": RESULT_FORMAT,
        "id": run_id,
        "trial": {
            "name": trial_name,
            "evidence_manifest": manifest_rel,
        },
        "verdict": overall_verdict,
        "evaluators": evaluator_records,
        "evidence_references": [
            {
                "role": "evidence_manifest",
                "path": manifest_rel,
                "sha256": _sha256_file(manifest_path),
            }
        ],
        "provenance": {
            "verifier_version": __version__,
            "config_ref": config_file.name,
            "config_sha256": _sha256_file(config_file),
            "commit": provenance_cfg.get("commit"),
            "started_at": started_at,
            "completed_at": completed_at,
            "ci_run_url": provenance_cfg.get("ci_run_url"),
        },
    }

    result_path = output_root / f"{run_id}.json"
    result_path.write_text(json.dumps(run_result, indent=2) + "\n", encoding="utf-8")
    return RunOutcome(
        run_id=run_id, verdict=overall_verdict, result_path=result_path, result=run_result
    )
