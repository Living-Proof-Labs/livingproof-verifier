# SPDX-License-Identifier: Apache-2.0
"""Coordinate declared evaluators on a configured trial and write one run folder via results."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import (
    Distribution,
    EntryPoint,
    PackageNotFoundError,
    distribution,
    entry_points,
)
from importlib.metadata import distributions as importlib_distributions
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

import click
from livingproof_results import (
    ROLE_EVALUATOR_OUTPUT,
    ROLE_EVALUATOR_RESULT,
    ROLE_EVIDENCE_MANIFEST,
    ROLE_FILE,
    ROLE_OBSERVATION,
    ROLE_STOP_RECORD,
    ROLE_THRESHOLDS,
    ROLE_VIDEO,
    Artifact,
    RunWriter,
    save_run,
)
from livingproof_results.run import default_layout, media_type_for

try:
    from livingproof_results import ROLE_REVIEW_INSTRUCTIONS

    _HAS_REVIEW_INSTRUCTIONS_ROLE = True
except ImportError:  # pragma: no cover - legacy --no-deps image without review-instructions role
    ROLE_REVIEW_INSTRUCTIONS = "review-instructions"
    _HAS_REVIEW_INSTRUCTIONS_ROLE = False
from livingproof_robot import (
    ControllableRobot,
    Robot,
    RobotCapability,
    RobotModel,
    RobotObservation,
    RobotResolutionError,
    RobotSchemaError,
    load_robot,
    validate_command,
    validate_model,
    validate_observation_values,
    validate_targets,
)
from livingproof_sim import (
    ContractValidationError,
    ControlledSimulator,
    EndRequest,
    EndTrial,
    RunResult,
    SimInfo,
    SimResolutionError,
    SimulationObservation,
    Simulator,
    classify_run,
    describe_sim,
    load_sim,
    validate_setup,
    validate_trial,
)
from livingproof_sim import (
    RunOutcome as TrialEnd,
)
from mcap.writer import Writer

from . import __version__
from .boundaries import (
    UNDECLARED,
    BoundaryPlan,
    PositionError,
    StartError,
    base_position,
    crossed_edge,
    end_word,
    plan_boundary,
)
from .catalog import Catalog, CatalogError, find_world, load_catalog
from .host_health import (
    HOST_HEALTH_PATH,
    HostHealthSampler,
    write_document,
)
from .live import (
    DEFAULT_LIVE_FINISH_TIMEOUT_S,
    LIVE_RECORD_FILE,
    ROLE_LIVE_RECORD,
    LiveFinishedEvaluator,
    LiveSession,
    build_live_record,
    compare_live_and_replay,
    extract_settled_tick,
    start_live_session,
    validate_live_spec,
)
from .naming import default_trial_name
from .records import (
    BOUNDARY_CHECK_SCHEMA,
    LIVE_RECORD_SCHEMA,
    STOP_RECORD_SCHEMA,
    RecordSchemaError,
    check_record,
)
from .scenario import (
    ResolvedScenario,
    ScenarioError,
    description_bytes,
    resolve_scenario,
    spec_bytes,
)
from .uuidv7 import uuid7

CONFIG_FORMAT = "livingproof-verifier-config/2.0.0"
PACKAGED_CONFIG_PREFIX = "packaged:"

# The evidence manifest the verifier generates for every run. This is the one format the
# evaluators read today; the verifier writes the document and nothing configures it.
EVIDENCE_MANIFEST_FORMAT = "livingproof-hallway-evidence/2.0.0"
ROBOT_MANIFEST_FORMAT = "livingproof-robot-manifest/0.1"
PRECONDITION_SCENARIO_SUPPORTED = "scenario_supported"

# The file name of the generated manifest under the run's ``evidence-manifest`` folder.
EVIDENCE_MANIFEST_FILE = "manifest.json"
STOP_RECORD_FILE = "stop.json"
BOUNDARY_CHECK_FILE = "boundary-check.json"
ROLE_BOUNDARY_CHECK = "x-boundary-check"
# The scenario spec and the world document a trial used, copied into the run (verifier#89).
ROLE_SCENARIO_SPEC = "x-scenario-spec"
ROLE_SCENARIO_DESCRIPTION = "x-scenario-description"
ROLE_WORLD = "x-world"
SCENARIO_SPEC_FILE = "parameters.json"
SCENARIO_DESCRIPTION_FILE = "description.json"
DIRECT_COMMAND_DESCRIPTION_FORMAT = "livingproof-direct-command-description/0.1"
DIRECT_COMMAND_REVIEW_INSTRUCTIONS_FILE = "direct-command.md"
WORLD_FILE = "world.json"
THRESHOLDS_FILE = "thresholds.json"
SIM_OBSERVATION_FILE = "sim-observations.mcap"
ROBOT_TOPIC = "/robot/observation"
ROBOT_SCHEMA = "livingproof.RobotObservation"
SIM_TOPIC = "/sim/observation"
SIM_SCHEMA = "livingproof.SimulationObservation"
MAX_DURATION_S = 600
MAX_LOOP_TICKS = 1_000_000
# One robot call (capabilities, observe, model, control). The default is 60 seconds.
# Nothing can raise it above the trial duration cap, so a hung call cannot wait forever.
DEFAULT_ROBOT_CALL_TIMEOUT_S = 60
MAX_ROBOT_CALL_TIMEOUT_S = MAX_DURATION_S


class VerificationExecutionError(RuntimeError):
    """Raised when a verification run cannot execute (distinct from a recorded FAIL)."""

    def __init__(self, message: str, *, outcome: RunOutcome | None = None) -> None:
        super().__init__(message)
        self.outcome = outcome


class RemovedConfigKeyError(VerificationExecutionError):
    """Raised when the configuration sets a key this format no longer accepts.

    ``key`` is the dotted name of the key, such as ``trial.evidence_manifest``.
    """

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


class MissingScenarioError(VerificationExecutionError):
    """Raised when the configuration sets no ``trial.name`` and the run has no scenario.

    The automatic name is built from the scenario, so there is nothing to name the trial after.
    ``key`` is the configuration key that would supply it, ``trial.scenario``.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.key = "trial.scenario"


class WorldDocumentError(VerificationExecutionError):
    """Raised when the configured world document does not name itself.

    ``key`` is the configuration key that names the world (``trial.world`` or
    ``trial.world.document``), and ``field`` is the document field that is missing, not a
    string or empty: ``id`` or ``content_version``. ``run.json`` names the world from these
    two, so a document without both is refused before anything runs or is written.
    """

    def __init__(self, key: str, field: str, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.field = field


@dataclass(frozen=True)
class RunOutcome:
    run_id: str
    verdict: str
    result_path: Path
    result: dict[str, Any]


def provenance_value(*candidates: object) -> object:
    """The first set value, stripped, for provenance.commit or provenance.ci_run_url.

    One rule at every level (flag, environment variable, config): a string is stripped,
    and an empty or whitespace-only one is unset, so the next level applies. None is
    unset. A value that is not a string is returned unchanged. With nothing set, None.
    """
    for candidate in candidates:
        if candidate is None:
            continue
        if isinstance(candidate, str):
            candidate = candidate.strip()
            if not candidate:
                continue
        return candidate
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _add(
    writer: RunWriter, source: Path, role: str, *, title: str, description: str, **kwargs: Any
) -> Artifact:
    try:
        return writer.add_file(source, role, title=title, description=description, **kwargs)
    except (OSError, ValueError) as exc:
        raise VerificationExecutionError(
            f"Cannot record {source.name!r} as {role!r}: {exc}"
        ) from exc


INSTALLED_PACKAGES_ENV = "LIVINGPROOF_VERIFIER_INSTALLED_PACKAGES"
_INSTALLED_WHEEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!\-]*\.whl\Z")
_INSTALLED_SHA256 = re.compile(r"^[0-9a-f]{64}\Z")


def _canonical_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _require_clean_token(value: object, *, field: str, entry_label: str, path: Path) -> str:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise VerificationExecutionError(
            f"Installed-packages entry {entry_label} in {path} has invalid {field!r}: "
            "expected a non-empty string without whitespace."
        )
    return value


def load_installed_packages(source: Path) -> list[dict[str, str]]:
    """Read and strictly validate `livingproof install --json` output for run provenance."""
    resolved = source.expanduser()
    if not resolved.exists():
        raise VerificationExecutionError(
            f"Installed-packages file does not exist: {resolved}. Provide the JSON file written "
            "by `livingproof install --json`."
        )
    if not resolved.is_file():
        raise VerificationExecutionError(
            f"Installed-packages path is not a regular file: {resolved}. Provide the JSON file "
            "written by `livingproof install --json`."
        )
    try:
        raw_text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VerificationExecutionError(
            f"Could not read installed-packages file {resolved}: {exc}."
        ) from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise VerificationExecutionError(
            f"Installed-packages file {resolved} is not valid JSON: {exc.msg}."
        ) from exc
    if not isinstance(payload, dict):
        raise VerificationExecutionError(
            f"Installed-packages file {resolved} must contain a JSON object with an 'installed' "
            "array from `livingproof install --json`."
        )
    installed = payload.get("installed")
    if not isinstance(installed, list) or not installed:
        raise VerificationExecutionError(
            f"Installed-packages file {resolved} must contain a non-empty 'installed' list from "
            "`livingproof install --json`."
        )

    allowed_keys = {"name", "version", "wheel", "sha256"}
    records: list[dict[str, str]] = []
    seen_canonical: dict[str, str] = {}
    for index, entry in enumerate(installed):
        if not isinstance(entry, dict):
            raise VerificationExecutionError(
                f"Installed-packages entry at index {index} in {resolved} must be a JSON object."
            )
        extra_keys = sorted(set(entry) - allowed_keys)
        if extra_keys:
            raise VerificationExecutionError(
                f"Installed-packages entry at index {index} in {resolved} has unexpected "
                f"field(s): {', '.join(extra_keys)}."
            )
        raw_name = entry.get("name")
        entry_label = (
            f"'{raw_name}'"
            if isinstance(raw_name, str) and raw_name.strip()
            else f"at index {index}"
        )
        if "wheel" not in entry or "sha256" not in entry:
            raise VerificationExecutionError(
                f"Installed-packages entry {entry_label} in {resolved} is missing 'wheel' or "
                "'sha256'. Upgrade `livingproof` so `livingproof install --json` records wheel "
                "filenames and SHA-256 digests."
            )
        name = _require_clean_token(raw_name, field="name", entry_label=entry_label, path=resolved)
        version = _require_clean_token(
            entry.get("version"), field="version", entry_label=f"'{name}'", path=resolved
        )
        wheel = entry.get("wheel")
        if not isinstance(wheel, str) or _INSTALLED_WHEEL.fullmatch(wheel) is None:
            raise VerificationExecutionError(
                f"Installed-packages entry '{name}' in {resolved} has invalid wheel filename "
                f"{wheel!r}; expected a bare `.whl` filename."
            )
        sha256 = entry.get("sha256")
        if not isinstance(sha256, str) or _INSTALLED_SHA256.fullmatch(sha256) is None:
            raise VerificationExecutionError(
                f"Installed-packages entry '{name}' in {resolved} has invalid sha256 {sha256!r}; "
                "expected 64 lowercase hexadecimal characters."
            )
        canonical = _canonical_dist_name(name)
        if canonical in seen_canonical:
            raise VerificationExecutionError(
                f"Duplicate installed-packages entry for '{name}' (conflicts with "
                f"'{seen_canonical[canonical]}', canonical name '{canonical}') in {resolved}."
            )
        seen_canonical[canonical] = name
        records.append({"name": name, "version": version, "wheel": wheel, "sha256": sha256})
    return records


IMAGE_VERSION_ENV = "LIVINGPROOF_IMAGE_VERSION"
IMAGE_REF_ENV = "LIVINGPROOF_IMAGE_REF"
_IMAGE_DIGEST = re.compile(r"@(sha256:[0-9a-f]{64})$")


def image_provenance(environ: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """The livingproof image this run is in, for provenance.image, or None outside one.

    The image bakes its version into LIVINGPROOF_IMAGE_VERSION. Whatever starts the
    container passes the digest-pinned reference it knows as LIVINGPROOF_IMAGE_REF
    (name:tag@sha256:...). Empty is unset. Without a version there is no image record,
    so a plain local install records nothing and never fails. The digest is the ref's
    sha256:... part, and is recorded only when the ref carries one.
    """
    env = os.environ if environ is None else environ
    version = env.get(IMAGE_VERSION_ENV, "").strip()
    if not version:
        return None
    image = {"version": version}
    ref = env.get(IMAGE_REF_ENV, "").strip()
    if ref:
        image["ref"] = ref
        match = _IMAGE_DIGEST.search(ref)
        if match:
            image["digest"] = match.group(1)
    return image


def _robot_provenance(robot_name: str) -> dict[str, str]:
    """provenance.robot: the name, plus the providing distribution, its version and entry point.

    Read from the installed `livingproof.robots` entry point without importing the provider. A
    robot whose entry point or distribution cannot be found records only its name.
    """
    record = {"name": robot_name}
    try:
        entry = _robot_entry_point(robot_name)
    except VerificationExecutionError:
        return record
    if entry is None:
        return record
    record["entry_point"] = entry.value
    dist = entry.dist
    if dist is not None and dist.version:
        record["distribution"] = dist.metadata["Name"] or dist.name
        record["version"] = dist.version
    return record


def livingproof_packages(
    *,
    in_image: bool,
    installed_records: list[dict[str, str]] | None,
    dists: Iterable[Distribution] | None = None,
) -> list[dict[str, str]]:
    """provenance.packages: every installed `livingproof*` distribution, its version and source.

    The source is `installed` for a distribution that `livingproof install` reported
    (`installed_records`) or that was installed from a file, URL or directory on top of what
    was already there (its metadata carries `direct_url.json`, as a wheel installed by path
    does). Every other distribution is `image` when the run is inside a livingproof image, and
    `installed` outside one, because nothing came from an image there. The list is sorted by
    canonical distribution name, one entry per distribution.
    """
    reported = {_canonical_dist_name(record["name"]) for record in installed_records or []}
    found: dict[str, dict[str, str]] = {}
    for dist in importlib_distributions() if dists is None else dists:
        raw_name = dist.metadata["Name"]
        if not raw_name:
            continue
        canonical = _canonical_dist_name(raw_name)
        if not canonical.startswith("livingproof") or canonical in found or not dist.version:
            continue
        on_top = canonical in reported or dist.read_text("direct_url.json") is not None
        found[canonical] = {
            "distribution": canonical,
            "version": dist.version,
            "source": "image" if in_image and not on_top else "installed",
        }
    return [found[name] for name in sorted(found)]


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise VerificationExecutionError(f"Cannot read {label} at {path}: {exc}") from exc
    except ValueError as exc:
        raise VerificationExecutionError(f"Invalid JSON in {label} at {path}: {exc}") from exc


def _resolve_path(base_dir: Path | None, raw: str, label: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise VerificationExecutionError(f"{label} must be a non-empty path string.")
    path = Path(raw)
    if not path.is_absolute():
        if base_dir is None:
            raise VerificationExecutionError(
                f"{label} must be an absolute path when using a packaged config, got {raw!r}."
            )
        path = (base_dir / path).resolve()
    return path


def _validate_evaluator_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise VerificationExecutionError("Evaluator descriptor must be a JSON object.")

    eval_id = spec.get("id")
    if not isinstance(eval_id, str) or not eval_id:
        raise VerificationExecutionError("Evaluator descriptor requires a non-empty 'id'.")

    grading = spec.get("grading", "none")
    if grading not in ("robot", "none"):
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' has invalid grading '{grading}'; expected 'robot' or 'none'."
        )

    entrypoint = spec.get("entrypoint")
    if (
        not isinstance(entrypoint, dict)
        or not isinstance(entrypoint.get("module"), str)
        or not entrypoint["module"].strip()
    ):
        raise VerificationExecutionError(f"Evaluator '{eval_id}' requires entrypoint.module.")

    arguments = spec.get("arguments")
    if not isinstance(arguments, list):
        raise VerificationExecutionError(f"Evaluator '{eval_id}' requires an arguments list.")

    exit_codes = spec.get("exit_codes")
    if not isinstance(exit_codes, dict) or exit_codes.get("0") != "result":
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' exit_codes must map '0' to 'result'."
        )

    validate_live_spec(spec, eval_id=eval_id, grading=grading, error_cls=VerificationExecutionError)

    return spec


def _load_evaluator_entry(entry: Any, base_dir: Path | None) -> tuple[dict[str, Any], str | None]:
    if isinstance(entry, str):
        package_name, expected_version, selected_id = _parse_evaluator_package_ref(entry)
        return _resolve_package_evaluator_spec(package_name, expected_version, selected_id)
    if not isinstance(entry, dict):
        raise VerificationExecutionError(
            "Each evaluator entry must be a JSON object, '<package>', or '<package>@<version>'."
        )
    if "descriptor" in entry:
        if "package" in entry:
            raise VerificationExecutionError(
                "Evaluator entry cannot specify both 'descriptor' and 'package'."
            )
        desc_path = _resolve_path(base_dir, entry["descriptor"], "evaluator.descriptor")
        if not desc_path.is_file():
            raise VerificationExecutionError(f"Evaluator descriptor not found: {desc_path}")
        spec = _load_json(desc_path, "evaluator descriptor")
    elif "package" in entry and not (isinstance(entry["package"], dict) and "entrypoint" in entry):
        package_name, expected_version, selected_id = _parse_evaluator_package_ref(entry)
        return _resolve_package_evaluator_spec(package_name, expected_version, selected_id)
    else:
        spec = entry

    return _validate_evaluator_spec(spec), None


def _load_evaluator_spec(entry: Any, base_dir: Path | None) -> dict[str, Any]:
    spec, _ = _load_evaluator_entry(entry, base_dir)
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
    scenario = payload.get("scenario")
    if isinstance(scenario, dict) and isinstance(scenario.get("steps"), list):
        return _fold_step_verdicts(scenario["steps"])
    integrity = payload.get("integrity")
    if isinstance(integrity, dict) and isinstance(integrity.get("run"), dict):
        return _integrity_run_verdict(integrity)
    return "INCONCLUSIVE"


def _states_verdict(payload: dict[str, Any]) -> bool:
    """Whether a result payload states a verdict that _extract_verdict reads."""
    for key in ("verdict", "conclusion", "outcome", "status"):
        val = payload.get(key)
        if isinstance(val, str) and val.upper() in ("PASS", "FAIL", "INCONCLUSIVE"):
            return True
    for section_key in ("scenario", "integrity"):
        section = payload.get(section_key)
        if isinstance(section, dict):
            for key in ("conclusion", "verdict", "outcome", "status"):
                val = section.get(key)
                if isinstance(val, str) and val.upper() in ("PASS", "FAIL", "INCONCLUSIVE"):
                    return True
    scenario = payload.get("scenario")
    if isinstance(scenario, dict) and isinstance(scenario.get("steps"), list):
        return True
    integrity = payload.get("integrity")
    return isinstance(integrity, dict) and isinstance(integrity.get("run"), dict)


def _integrity_run_verdict(integrity: dict[str, Any]) -> str:
    """One verdict from a ``livingproof-evaluator-result/2.0.0`` integrity payload.

    That payload has no robot verdict (its schema rejects ``verdict``). Its own judgement is
    ``integrity.run.test_system_status``: COMPLETED means the reported checks found a
    trustworthy test system; ERROR (a test-system finding) and INCONCLUSIVE (no check was
    applicable) both carry ``run.conclusion: INCONCLUSIVE``. Only a COMPLETED run with
    ``success`` true, no conclusion, every trial row COMPLETED, and at least one applicable check
    with every applicable check succeeded is a PASS here. Anything
    else, including a missing or unknown status, is INCONCLUSIVE: an untrusted test system never
    grades the run PASS, and this payload never produces FAIL.
    """
    run = integrity["run"]
    trials = integrity.get("trials")
    trusted = (
        run.get("test_system_status") == "COMPLETED"
        and run.get("success") is True
        and "conclusion" not in run
        and isinstance(trials, list)
        and len(trials) > 0
        and all(
            isinstance(trial, dict) and trial.get("test_system_status") == "COMPLETED"
            for trial in trials
        )
        and _some_applicable_check_and_all_applicable_succeeded(integrity.get("checks"))
    )
    return "PASS" if trusted else "INCONCLUSIVE"


def _some_applicable_check_and_all_applicable_succeeded(checks: Any) -> bool:
    """True when at least one check was applicable and every applicable check succeeded.

    Earlier integrity result formats read COMPLETED, success true and 100 even when no reported
    check was applicable; evaluator-run says that reading does not mean the run was trustworthy.
    A check that was not applicable judged nothing and is outside the run's percentage, so it
    neither counts towards trust nor against it. A check entry that is not an object, or whose
    ``applicable`` is not a boolean, is not a judgement the run can rest on.
    """
    if not isinstance(checks, list) or not checks:
        return False
    if not all(isinstance(c, dict) and isinstance(c.get("applicable"), bool) for c in checks):
        return False
    applicable = [c for c in checks if c["applicable"] is True]
    return bool(applicable) and all(c.get("success") is True for c in applicable)


def _fold_step_verdicts(steps: list[Any]) -> str:
    """One verdict from a scenario payload's per-step verdicts.

    A ``livingproof-evaluator-result/1.x`` scenario result has no top-level verdict: its
    grade is ``scenario.steps[].verdict`` (PASS, FAIL, INCONCLUSIVE or NOT_EVALUATED). A step
    that was not evaluated, or whose verdict is missing or unknown, has not shown a pass, so it
    counts as INCONCLUSIVE. The steps then fold with the run's own rule
    (:func:`_aggregate_verdict`): any FAIL is FAIL, else any INCONCLUSIVE is INCONCLUSIVE, else
    PASS. No steps is INCONCLUSIVE.
    """
    verdicts: list[str] = []
    for step in steps:
        value = step.get("verdict") if isinstance(step, dict) else None
        upper = value.upper() if isinstance(value, str) else ""
        verdicts.append(upper if upper in ("PASS", "FAIL") else "INCONCLUSIVE")
    return _aggregate_verdict(verdicts)


def _extract_evaluator_version(payload: dict[str, Any]) -> str:
    evaluator = payload.get("evaluator")
    if isinstance(evaluator, dict) and isinstance(evaluator.get("version"), str):
        return evaluator["version"]
    return "unknown"


def _extract_evaluator_title(payload: dict[str, Any]) -> str | None:
    """The evaluator's own name for itself: its ``display_name``, else its descriptor's ``title``.

    livingproof-results 4.0.0 requires a title on every evaluator in ``run.json`` and defines it
    as supplied by the evaluator. A result that gives neither name has none; the caller then
    uses the evaluator's id.
    """
    evaluator = payload.get("evaluator")
    descriptor = payload.get("descriptor")
    for holder, key in ((evaluator, "display_name"), (descriptor, "title")):
        if isinstance(holder, dict):
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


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


def _automatic_trial_name(
    scenario_ref: str | None,
    trial: dict[str, Any],
    robot_ref: str | None,
    sim_ref: str | None,
    robot_profile: dict[str, Any] | None,
    configuration_profile: dict[str, Any] | None,
) -> str:
    """The name for a trial whose configuration sets no ``trial.name`` (see ``naming``)."""
    if scenario_ref is None or not scenario_ref.strip():
        raise MissingScenarioError(
            "Configuration 'trial.name' is not set and there is no scenario to name the trial "
            "after: set 'trial.scenario' (or --scenario), or set 'trial.name'."
        )
    overrides: dict[str, Any] = {}
    for key in ("duration_s", "command"):
        if trial.get(key) is not None:
            overrides[key] = trial[key]
    if trial.get("robot_profile") is not None:
        overrides["robot_profile"] = robot_profile
    if trial.get("configuration_profile") is not None:
        overrides["configuration_profile"] = configuration_profile
    configuration = trial.get("configuration")
    try:
        return default_trial_name(
            scenario_ref,
            options=configuration if isinstance(configuration, str) else None,
            robot=robot_ref,
            sim=sim_ref,
            overrides=overrides,
        )
    except ValueError as exc:
        raise MissingScenarioError(
            f"Cannot name the trial from scenario {scenario_ref!r}: {exc}"
        ) from exc


def _check_trial_name(trial_name: str) -> None:
    """Refuse a trial name that is not one safe path segment, before any robot or simulator runs.

    The name is a folder in the evidence manifest's relative path to the trial file
    (``trials/<name>/trial.json``) and in scratch paths. livingproof-results 4.0.0 no longer puts
    it in a run path, so ``RunWriter`` does not check it. This asks results' own
    ``default_layout`` whether the name is a single path segment, the rule it applies to a file name.
    """
    try:
        default_layout(trial_name, ROLE_FILE)
    except ValueError as exc:
        raise VerificationExecutionError(f"Cannot record trial {trial_name!r}: {exc}") from exc


_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9-]*")
_PROVIDER_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
ROBOT_ENTRY_POINT_GROUP = "livingproof.robots"


_EVALUATOR_PACKAGE_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
EVALUATOR_DESCRIPTOR_FILE = "livingproof-evaluator.json"
EVALUATOR_IMPLEMENTATION_FORMAT_PREFIX = "livingproof-evaluator-implementation/"
_EVALUATOR_PACKAGE_SCAN_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "build",
        "dist",
        "docs",
        "examples",
        "fixtures",
        "node_modules",
        "test",
        "tests",
    }
)


def _parse_evaluator_package_ref(entry: str | dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Parse ``<package>[@<version>]`` or ``{"package", optional "version", optional "id"}``."""
    if isinstance(entry, str):
        if "@" not in entry:
            if _EVALUATOR_PACKAGE_NAME.fullmatch(entry) is None:
                raise VerificationExecutionError(
                    f"Evaluator reference {entry!r} must look like <package> or "
                    '<package>@<version>, or use {"descriptor": "..."}.'
                )
            return entry, None, None
        pkg_name, version = entry.split("@", 1)
        if (
            _EVALUATOR_PACKAGE_NAME.fullmatch(pkg_name) is None
            or _PROVIDER_VERSION.fullmatch(version) is None
        ):
            raise VerificationExecutionError(
                f"Evaluator reference {entry!r} must look like <package> or "
                '<package>@<version>, or use {"descriptor": "..."}.'
            )
        return pkg_name, version, None

    unknown = set(entry) - {"package", "version", "id"}
    if unknown:
        keys = ", ".join(sorted(unknown))
        raise VerificationExecutionError(
            f"Evaluator package reference has unsupported keys: {keys}."
        )

    raw_pkg = entry.get("package")
    if not isinstance(raw_pkg, str) or not raw_pkg:
        raise VerificationExecutionError(
            "Evaluator 'package' must be a non-empty distribution name or '<package>@<version>'."
        )

    version: str | None
    if "@" in raw_pkg:
        if "version" in entry:
            raise VerificationExecutionError(
                "Evaluator entry cannot specify both '<package>@<version>' and 'version'."
            )
        pkg_name, version = raw_pkg.split("@", 1)
        if (
            _EVALUATOR_PACKAGE_NAME.fullmatch(pkg_name) is None
            or _PROVIDER_VERSION.fullmatch(version) is None
        ):
            raise VerificationExecutionError(
                f"Evaluator package reference {raw_pkg!r} must look like <package>@<version>."
            )
    else:
        if _EVALUATOR_PACKAGE_NAME.fullmatch(raw_pkg) is None:
            raise VerificationExecutionError(
                f"Evaluator package name {raw_pkg!r} is not a valid distribution name."
            )
        pkg_name = raw_pkg
        if "version" in entry:
            raw_version = entry["version"]
            if not isinstance(raw_version, str) or _PROVIDER_VERSION.fullmatch(raw_version) is None:
                raise VerificationExecutionError(
                    f"Evaluator package {pkg_name!r} requires a valid 'version' string."
                )
            version = raw_version
        else:
            version = None

    selected_id: str | None = None
    if "id" in entry:
        raw_id = entry["id"]
        if not isinstance(raw_id, str) or not raw_id:
            raise VerificationExecutionError(
                "Evaluator package reference 'id' must be a non-empty string."
            )
        selected_id = raw_id

    return pkg_name, version, selected_id


def _editable_package_roots(
    dist: Distribution, editable_root: Path, resolved_root: Path
) -> list[Path]:
    """Return non-test source directories inside an editable checkout."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add_dir(directory: Path) -> None:
        if not directory.is_dir():
            return
        try:
            resolved_dir = directory.resolve()
        except OSError:
            return
        if not resolved_dir.is_relative_to(resolved_root):
            return
        if resolved_dir not in seen:
            seen.add(resolved_dir)
            roots.append(directory)

    try:
        top_entries = sorted(editable_root.iterdir(), key=lambda p: p.name)
    except OSError:
        top_entries = []

    def _eligible_flat_dirs(*, require_init: bool) -> list[Path]:
        dirs: list[Path] = []
        for child in top_entries:
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and child.name not in _EVALUATOR_PACKAGE_SCAN_SKIP_DIRS
                and not child.name.endswith((".dist-info", ".egg-info"))
                and (not require_init or (child / "__init__.py").is_file())
            ):
                dirs.append(child)
        return dirs

    for rel in dist.files or ():
        if rel.suffix != ".pth" or rel.is_absolute() or any(part == ".." for part in rel.parts):
            continue
        pth_path = Path(str(dist.locate_file(rel)))
        if not pth_path.is_file():
            continue
        try:
            lines = pth_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith(("#", "import ")):
                continue
            target = Path(line)
            if not target.is_absolute():
                target = pth_path.parent / target
            try:
                resolved_target = target.resolve()
            except OSError:
                continue
            if resolved_target == resolved_root:
                for child in _eligible_flat_dirs(require_init=True):
                    _add_dir(child)
            elif resolved_target.is_relative_to(resolved_root):
                _add_dir(target)

    src_dir = editable_root / "src"
    if src_dir.is_dir():
        _add_dir(src_dir)
    else:
        try:
            top_level_raw = dist.read_text("top_level.txt")
        except OSError:
            top_level_raw = None
        if top_level_raw:
            for mod_name in top_level_raw.splitlines():
                mod_name = mod_name.strip()
                if mod_name and "/" not in mod_name and "\\" not in mod_name:
                    _add_dir(editable_root / mod_name)
        for child in _eligible_flat_dirs(require_init=True):
            _add_dir(child)
        if not roots:
            for child in _eligible_flat_dirs(require_init=False):
                _add_dir(child)
    return roots


def _candidate_sha256(resolved: Path) -> bytes | None:
    try:
        if not resolved.is_file():
            return None
        return hashlib.sha256(resolved.read_bytes()).digest()
    except OSError:
        return None


def _evaluator_descriptor_candidates(dist: Distribution) -> list[tuple[Path, Path]]:
    """Return ``(candidate_path, containment_root)`` pairs inside ``dist`` without importing."""
    found: list[tuple[Path, Path]] = []
    seen_resolved: set[Path] = set()
    # Hatchling editable installs copy force-include descriptors (like root
    # livingproof-evaluator.json) into site-packages (recorded in RECORD) while
    # direct_url.json also points at the editable checkout root. Track RECORD
    # file digests so identical copies in the editable checkout are not
    # counted twice, without masking genuine duplicates within RECORD or within
    # the checkout itself.
    record_digest_counts: Counter[bytes] = Counter()

    def _add_candidate(
        path: Path, containment_root: Path, *, from_editable_scan: bool = False
    ) -> None:
        if not (path.is_file() or path.is_symlink()):
            return
        try:
            resolved = path.resolve()
        except OSError:
            resolved = None
        if resolved is not None and resolved.is_relative_to(containment_root):
            if resolved in seen_resolved:
                return
            digest = _candidate_sha256(resolved)
            if from_editable_scan:
                if digest is not None and record_digest_counts[digest] > 0:
                    record_digest_counts[digest] -= 1
                    seen_resolved.add(resolved)
                    return
            elif digest is not None:
                record_digest_counts[digest] += 1
            seen_resolved.add(resolved)
        found.append((path, containment_root))

    dist_root = Path(str(dist.locate_file(""))).resolve()
    json_rels: list[Any] = []
    for rel in dist.files or ():
        if any(
            part.endswith(".dist-info") or part == "__pycache__" or part == ".."
            for part in rel.parts
        ):
            continue
        if rel.is_absolute() or rel.suffix != ".json":
            continue
        if rel.name != EVALUATOR_DESCRIPTOR_FILE and any(
            part in _EVALUATOR_PACKAGE_SCAN_SKIP_DIRS for part in rel.parts[:-1]
        ):
            continue
        json_rels.append(rel)

    json_rels.sort(
        key=lambda f: (0 if f.name == EVALUATOR_DESCRIPTOR_FILE else 1, len(f.parts), f.as_posix())
    )
    for rel in json_rels:
        try:
            path = Path(str(dist.locate_file(rel)))
        except OSError:
            continue
        _add_candidate(path, dist_root)

    try:
        direct_raw = dist.read_text("direct_url.json")
    except OSError:
        direct_raw = None
    if direct_raw:
        try:
            direct = json.loads(direct_raw)
        except ValueError:
            direct = None
        dir_info = direct.get("dir_info") if isinstance(direct, dict) else None
        url = direct.get("url") if isinstance(direct, dict) else None
        if (
            isinstance(dir_info, dict)
            and dir_info.get("editable") is True
            and isinstance(url, str)
            and url.startswith("file://")
        ):
            editable_root = Path(unquote(urlsplit(url).path))
            if editable_root.is_dir():
                editable_root_resolved = editable_root.resolve()
                root_descriptor = editable_root / EVALUATOR_DESCRIPTOR_FILE
                _add_candidate(root_descriptor, editable_root_resolved, from_editable_scan=True)
                for scan_root in _editable_package_roots(
                    dist, editable_root, editable_root_resolved
                ):
                    for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
                        dirnames[:] = sorted(
                            d
                            for d in dirnames
                            if not d.startswith(".")
                            and d not in _EVALUATOR_PACKAGE_SCAN_SKIP_DIRS
                            and not d.endswith((".dist-info", ".egg-info"))
                        )
                        current_dir = Path(dirpath)
                        for filename in sorted(filenames):
                            if filename.endswith(".json"):
                                _add_candidate(
                                    current_dir / filename,
                                    editable_root_resolved,
                                    from_editable_scan=True,
                                )

    return found


def _read_package_descriptor_candidate(
    dist: Distribution,
    path: Path,
    containment_root: Path,
) -> tuple[bool, dict[str, Any]] | None:
    """Validate and parse a packaged evaluator descriptor, returning ``(is_primary, spec)``."""
    is_primary = path.name == EVALUATOR_DESCRIPTOR_FILE
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise VerificationExecutionError(
            f"Cannot resolve evaluator descriptor {path.name!r} in package {dist.name!r}: {exc}"
        ) from exc
    if not resolved.is_relative_to(containment_root):
        raise VerificationExecutionError(
            f"Evaluator descriptor {path.name!r} in package {dist.name!r} resolves outside "
            "the package directory."
        )
    if not resolved.is_file():
        if is_primary:
            raise VerificationExecutionError(
                f"Evaluator descriptor {path.name!r} in package {dist.name!r} is missing."
            )
        return None

    if is_primary:
        doc = _load_json(resolved, f"evaluator descriptor in package {dist.name!r}")
        if not isinstance(doc, dict):
            raise VerificationExecutionError(
                f"Evaluator descriptor in package {dist.name!r} at {resolved} must be a JSON object."
            )
    else:
        try:
            doc = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        fmt = doc.get("format")
        pkg_meta = doc.get("package")
        if (
            not isinstance(fmt, str)
            or not fmt.startswith(EVALUATOR_IMPLEMENTATION_FORMAT_PREFIX)
            or not isinstance(pkg_meta, dict)
            or not isinstance(pkg_meta.get("name"), str)
            or _canonical_dist_name(pkg_meta["name"]) != _canonical_dist_name(dist.name)
        ):
            return None

    pkg_meta = doc.get("package")
    if isinstance(pkg_meta, dict) and isinstance(pkg_meta.get("name"), str):
        if _canonical_dist_name(pkg_meta["name"]) != _canonical_dist_name(dist.name):
            raise VerificationExecutionError(
                f"Evaluator descriptor {resolved.name!r} in package {dist.name!r} declares "
                f"package {pkg_meta['name']!r}, expected {dist.name!r}."
            )
    elif is_primary and "package" in doc and pkg_meta is not None:
        raise VerificationExecutionError(
            f"Evaluator descriptor {resolved.name!r} in package {dist.name!r} has invalid "
            "'package' metadata."
        )

    return is_primary, _validate_evaluator_spec(doc)


def _resolve_package_evaluator_spec(
    package_name: str, expected_version: str | None, selected_id: str | None
) -> tuple[dict[str, Any], str]:
    """Resolve and load an evaluator descriptor and version from an installed Python package."""
    try:
        dist = distribution(package_name)
    except PackageNotFoundError as exc:
        raise VerificationExecutionError(
            f"Evaluator package {package_name!r} is not installed."
        ) from exc

    installed = dist.version
    if expected_version is not None:
        if not installed or installed != expected_version:
            raise VerificationExecutionError(
                f"Evaluator package {dist.name!r} is installed at version "
                f"{installed or 'unknown'}, not {expected_version}."
            )
    elif not installed:
        raise VerificationExecutionError(
            f"Evaluator package {dist.name!r} has no installed version."
        )
    pkg_label = f"{dist.name!r}@{installed}"

    descriptors: list[tuple[bool, dict[str, Any]]] = []
    for candidate_path, containment_root in _evaluator_descriptor_candidates(dist):
        parsed = _read_package_descriptor_candidate(dist, candidate_path, containment_root)
        if parsed is not None:
            descriptors.append(parsed)

    if selected_id is not None:
        matches = [spec for _, spec in descriptors if spec["id"] == selected_id]
        if len(matches) == 1:
            return matches[0], installed
        if len(matches) > 1:
            raise VerificationExecutionError(
                f"Evaluator id {selected_id!r} matched multiple descriptors in package {pkg_label}."
            )
        available = ", ".join(sorted({spec["id"] for _, spec in descriptors})) or "none"
        raise VerificationExecutionError(
            f"Evaluator id {selected_id!r} was not found in package "
            f"{pkg_label}; available descriptors: {available}."
        )

    primary = [spec for is_primary, spec in descriptors if is_primary]
    if len(primary) == 1:
        return primary[0], installed
    if len(primary) > 1:
        ids = ", ".join(sorted(spec["id"] for spec in primary))
        raise VerificationExecutionError(
            f"Evaluator package {pkg_label} provides multiple "
            f"'{EVALUATOR_DESCRIPTOR_FILE}' descriptors ({ids}); specify 'id' to select one."
        )

    all_specs = [spec for _, spec in descriptors]
    if len(all_specs) == 1:
        return all_specs[0], installed
    if len(all_specs) > 1:
        ids = ", ".join(sorted(spec["id"] for spec in all_specs))
        raise VerificationExecutionError(
            f"Evaluator package {pkg_label} provides multiple "
            f"descriptors ({ids}); specify 'id' in the evaluator entry to select one."
        )

    raise VerificationExecutionError(
        f"Evaluator package {pkg_label} does not ship "
        f"'{EVALUATOR_DESCRIPTOR_FILE}' or a matching implementation descriptor."
    )


def _load_package_evaluator_spec(
    package_name: str, expected_version: str | None, selected_id: str | None
) -> dict[str, Any]:
    spec, _ = _resolve_package_evaluator_spec(package_name, expected_version, selected_id)
    return spec


def _parse_provider_ref(raw: str, *, source: str, require_version: bool) -> tuple[str, str | None]:
    """Split ``raw`` into ``(id, expected_version)``; config refs require ``<id>@<version>``."""
    if "@" in raw:
        provider_id, version = raw.split("@", 1)
        if (
            _PROVIDER_NAME.fullmatch(provider_id) is None
            or _PROVIDER_VERSION.fullmatch(version) is None
        ):
            raise VerificationExecutionError(
                f"{source} {raw!r} must look like <id>@<version>, such as mock@1.0.0."
            )
        return provider_id, version
    if require_version:
        raise VerificationExecutionError(
            f"{source} {raw!r} must look like <id>@<version>, such as mock@1.0.0."
        )
    return raw, None


def _robot_json_candidates(dist: Distribution) -> list[Path]:
    """Return candidate ``robot.json`` file paths in ``dist`` without importing its modules."""
    found: list[Path] = []
    files = dist.files or ()
    candidates = sorted(
        (f for f in files if f.name == "robot.json"),
        key=lambda f: (len(f.parts), f.as_posix()),
    )
    for rel in candidates:
        try:
            path = Path(str(dist.locate_file(rel)))
        except OSError:
            continue
        if path.is_file():
            found.append(path)
    try:
        direct_raw = dist.read_text("direct_url.json")
    except OSError:
        direct_raw = None
    if direct_raw:
        try:
            direct = json.loads(direct_raw)
            url = direct.get("url") if isinstance(direct, dict) else None
            if isinstance(url, str) and url.startswith("file://"):
                root = Path(unquote(urlsplit(url).path))
                candidate = root / "robot.json"
                if candidate.is_file() and candidate not in found:
                    found.append(candidate)
        except (OSError, ValueError):
            pass
    return found


def _find_dist_robot_profile(dist: Distribution) -> tuple[dict[str, Any], Path] | None:
    """Locate and parse a robot package's bundled ``robot.json`` without importing its modules."""
    for path in _robot_json_candidates(dist):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("id"), str) and doc["id"]:
            return doc, path
    return None


def _robot_profile_id(dist: Distribution) -> str | None:
    """Read a robot package's bundled ``robot.json`` id without importing its modules."""
    loaded = _find_dist_robot_profile(dist)
    return loaded[0]["id"] if loaded is not None else None


def _read_dist_robot_profile(dist: Distribution, robot_ref: str) -> tuple[dict[str, Any], Path]:
    """Load the selected robot package's bundled ``robot.json`` or raise a clear error."""
    loaded = _find_dist_robot_profile(dist)
    if loaded is not None:
        return loaded
    if _robot_json_candidates(dist):
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) has an invalid 'robot.json' profile."
        )
    raise VerificationExecutionError(
        f"Robot {robot_ref!r} ({dist.name}) does not bundle a robot profile ('robot.json'); "
        "set 'trial.robot_profile' and 'trial.configuration_profile'."
    )


def _robot_manifest_candidates(
    dist: Distribution, robot_json_path: Path | None = None
) -> list[Path]:
    """Return candidate ``manifest.json`` file paths in ``dist`` without importing its modules."""
    found: list[Path] = []
    if robot_json_path is None:
        loaded = _find_dist_robot_profile(dist)
        if loaded is not None:
            robot_json_path = loaded[1]
    if robot_json_path is not None:
        beside = robot_json_path.parent / "manifest.json"
        if beside.is_file():
            found.append(beside)
    files = dist.files or ()
    candidates = sorted(
        (f for f in files if f.name == "manifest.json"),
        key=lambda f: (len(f.parts), f.as_posix()),
    )
    for rel in candidates:
        try:
            path = Path(str(dist.locate_file(rel)))
        except OSError:
            continue
        if path.is_file() and path not in found:
            found.append(path)
    try:
        direct_raw = dist.read_text("direct_url.json")
    except OSError:
        direct_raw = None
    if direct_raw:
        try:
            direct = json.loads(direct_raw)
            url = direct.get("url") if isinstance(direct, dict) else None
            dir_info = direct.get("dir_info") if isinstance(direct, dict) else None
            is_editable = isinstance(dir_info, dict) and dir_info.get("editable") is True
            if is_editable and isinstance(url, str):
                parsed = urlsplit(url)
                if parsed.scheme == "file" and parsed.netloc in ("", "localhost"):
                    root = Path(unquote(parsed.path))
                    candidate = root / "manifest.json"
                    if candidate.is_file() and candidate not in found:
                        found.append(candidate)
        except (OSError, ValueError):
            pass
    return found


def _check_scenario_supported(
    dist: Distribution | None,
    robot_ref: str | None,
    resolved_scenario: ResolvedScenario | None,
    *,
    robot_json_path: Path | None = None,
) -> list[dict[str, Any]] | None:
    """Return unmet ``scenario_supported`` precondition entries, or ``None`` when allowed.

    Malformed or schema-invalid robot manifests raise ``VerificationExecutionError`` because
    corrupt test-system inputs are execution errors, never ``UNSUPPORTED``.
    """
    if resolved_scenario is None or not resolved_scenario.requires_scenario_supported:
        return None
    if dist is None:
        return None
    scenario_id = resolved_scenario.ref.split("@", 1)[0]
    candidates = _robot_manifest_candidates(dist, robot_json_path)
    if not candidates:
        return [
            {
                "name": PRECONDITION_SCENARIO_SUPPORTED,
                "met": False,
                "detail": (
                    f"{scenario_id} is not named by the robot manifest scenarios "
                    f"(robot package {dist.name!r} does not bundle manifest.json)"
                ),
            }
        ]
    manifest_path = candidates[0]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) has an invalid 'manifest.json': {exc}."
        ) from exc
    if not isinstance(manifest, dict):
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) manifest {manifest_path.name!r} must be a JSON object."
        )
    fmt = manifest.get("format")
    if fmt != ROBOT_MANIFEST_FORMAT:
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) manifest has format {fmt!r}; "
            f"expected {ROBOT_MANIFEST_FORMAT!r}."
        )
    if "scenarios" not in manifest:
        return [
            {
                "name": PRECONDITION_SCENARIO_SUPPORTED,
                "met": False,
                "detail": (
                    f"{scenario_id} is not named by the robot manifest scenarios "
                    "(manifest has no 'scenarios' list)"
                ),
            }
        ]
    scenarios = manifest["scenarios"]
    if not isinstance(scenarios, list) or any(
        not isinstance(item, str) or not item.strip() for item in scenarios
    ):
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) manifest 'scenarios' must be a list of "
            "non-empty strings."
        )
    if scenario_id not in scenarios:
        return [
            {
                "name": PRECONDITION_SCENARIO_SUPPORTED,
                "met": False,
                "detail": f"{scenario_id} is not named by the robot manifest scenarios",
            }
        ]
    return None


def _load_dist_configuration_profile(
    dist: Distribution,
    robot_ref: str,
    robot_doc: dict[str, Any],
    robot_json_path: Path,
    config_name: str,
) -> dict[str, Any]:
    """Load ``config_name`` from ``robot_doc`` relative to the package's ``robot.json``."""
    configs = robot_doc.get("configurations")
    if not isinstance(configs, list):
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) profile {robot_json_path.name!r} has invalid "
            "'configurations'."
        )
    by_name: dict[str, str] = {}
    for entry in configs:
        if not isinstance(entry, dict):
            raise VerificationExecutionError(
                f"Robot {robot_ref!r} ({dist.name}) profile {robot_json_path.name!r} has an "
                "invalid configuration entry."
            )
        name = entry.get("name")
        rel_path = entry.get("path")
        if not isinstance(name, str) or not name or not isinstance(rel_path, str) or not rel_path:
            raise VerificationExecutionError(
                f"Robot {robot_ref!r} ({dist.name}) profile {robot_json_path.name!r} has a "
                "configuration entry missing 'name' or 'path'."
            )
        if name in by_name:
            raise VerificationExecutionError(
                f"Robot {robot_ref!r} ({dist.name}) profile {robot_json_path.name!r} defines "
                f"configuration {name!r} more than once."
            )
        by_name[name] = rel_path
    if config_name not in by_name:
        available = ", ".join(sorted(by_name)) or "none"
        raise VerificationExecutionError(
            f"Unknown configuration {config_name!r} for robot {robot_ref!r} ({dist.name}); "
            f"available configurations: {available}."
        )
    rel_raw = by_name[config_name]
    if "\x00" in rel_raw:
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) configuration {config_name!r} has unsafe path "
            f"{rel_raw!r}."
        )
    rel = PurePosixPath(rel_raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) configuration {config_name!r} has unsafe path "
            f"{rel_raw!r}."
        )
    bundle_root = robot_json_path.parent.resolve()
    cfg_path = (robot_json_path.parent / rel_raw).resolve()
    if not cfg_path.is_relative_to(bundle_root):
        raise VerificationExecutionError(
            f"Robot {robot_ref!r} ({dist.name}) configuration {config_name!r} path {rel_raw!r} "
            "escapes the robot profile directory."
        )
    if not cfg_path.is_file():
        raise VerificationExecutionError(
            f"Configuration {config_name!r} profile not found in robot {robot_ref!r} "
            f"({dist.name}): {rel_raw}."
        )
    doc = _load_json(cfg_path, f"robot {robot_ref!r} configuration {config_name!r}")
    if not isinstance(doc, dict):
        raise VerificationExecutionError(
            f"Configuration {config_name!r} profile {cfg_path} must be a JSON object."
        )
    return doc


def _robot_entry_point(robot_id: str) -> EntryPoint | None:
    """Find the installed ``livingproof.robots`` entry point for ``robot_id`` without importing."""
    entries = [
        entry
        for entry in entry_points(group=ROBOT_ENTRY_POINT_GROUP)
        if _PROVIDER_NAME.fullmatch(entry.name) is not None
    ]
    exact = [entry for entry in entries if entry.name == robot_id]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    by_profile = [
        entry
        for entry in entries
        if entry.dist is not None and _robot_profile_id(entry.dist) == robot_id
    ]
    if len(by_profile) == 1:
        return by_profile[0]
    if len(by_profile) > 1:
        details = ", ".join(
            sorted(
                f"{entry.dist.name} ({entry.value})"
                for entry in by_profile
                if entry.dist is not None
            )
        )
        raise VerificationExecutionError(
            f"Cannot resolve robot {robot_id!r}: multiple distributions provide robot "
            f"{robot_id!r}: {details}."
        )
    if robot_id != "robot":
        target_dist = f"livingproof-{robot_id}"
        by_dist = [
            entry
            for entry in entries
            if entry.dist is not None
            and _canonical_dist_name(entry.dist.name) == target_dist
            and _robot_profile_id(entry.dist) is None
        ]
        if len(by_dist) == 1:
            return by_dist[0]
    return None


def _resolve_robot(name: str) -> Robot:
    try:
        return load_robot(name)
    except RobotResolutionError as exc:
        raise VerificationExecutionError(f"Cannot resolve robot {name!r}: {exc}") from exc


def _inspect_robot_ref(
    ref: str, *, source: str, require_version: bool
) -> tuple[str, Distribution | None]:
    """Resolve robot entry-point name and distribution metadata without importing the provider."""
    robot_id, expected_version = _parse_provider_ref(
        ref, source=source, require_version=require_version
    )
    entry = _robot_entry_point(robot_id) if _PROVIDER_NAME.fullmatch(robot_id) else None
    load_name = entry.name if entry is not None else robot_id
    if expected_version is not None:
        if entry is None:
            _resolve_robot(load_name)
            raise VerificationExecutionError(
                f"Cannot resolve robot {robot_id!r}: no installed provider."
            )
        dist = entry.dist
        installed = dist.version if dist is not None else None
        if dist is None or not installed:
            raise VerificationExecutionError(
                f"Cannot resolve robot {robot_id!r}: provider {entry.value!r} has no "
                "distribution metadata."
            )
        if installed != expected_version:
            raise VerificationExecutionError(
                f"Robot {robot_id!r} ({dist.name}) is installed at version {installed}, "
                f"not {expected_version}."
            )
    return load_name, entry.dist if entry is not None else None


def _resolve_robot_ref(ref: str, *, source: str, require_version: bool) -> tuple[Robot, str]:
    """Resolve a robot reference (``<id>@<version>`` or ``<id>``) and verify installed version."""
    load_name, _ = _inspect_robot_ref(ref, source=source, require_version=require_version)
    return _resolve_robot(load_name), load_name


class _RobotCallFailure(Exception):
    """A robot call raised ``SystemExit`` or did not return within its timeout.

    Callers already turn an ``Exception`` from a robot method into a
    ``VerificationExecutionError``, which the command reports as exit 1.
    ``SystemExit`` is a ``BaseException``, so without this it would leave the
    process with the robot's own status and no message.
    """


def _check_robot_call_timeout(timeout_s: float) -> float:
    """Return ``timeout_s`` as a float, or refuse a value outside ``(0, MAX]``."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= MAX_ROBOT_CALL_TIMEOUT_S
    ):
        raise VerificationExecutionError(
            f"Robot call timeout must be a number of seconds greater than 0 and at most "
            f"{MAX_ROBOT_CALL_TIMEOUT_S:g}, got {timeout_s!r}."
        )
    return float(timeout_s)


def _call_robot(name: str, method: str, call: Callable[[], Any], timeout_s: float) -> Any:
    """Run one robot method and wait at most ``timeout_s`` seconds.

    The method runs on a daemon thread. ``SystemExit`` is reported as
    ``_RobotCallFailure`` so the verifier exits 1 with a message, the same way
    it reports any other failure of this method. ``KeyboardInterrupt`` is raised
    again. A method that is still running when the limit is reached fails the
    same way; the process can exit because the thread is a daemon. ``apply`` is
    not involved.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = call()
        except KeyboardInterrupt as exc:
            box["error"] = exc
        except SystemExit as exc:
            box["error"] = exc
        except Exception as exc:  # noqa: BLE001 - recorded here and raised on the caller thread
            box["error"] = exc

    worker = threading.Thread(target=target, name=f"livingproof-robot-{method}", daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise _RobotCallFailure(f"timed out after {timeout_s:g} seconds")
    if "error" not in box:
        return box["value"]
    error = box["error"]
    if isinstance(error, KeyboardInterrupt):
        raise error
    if isinstance(error, SystemExit):
        raise _RobotCallFailure(f"SystemExit({error.code!r})") from error
    raise error


def _drive_robot(robot: Robot, name: str, timeout_s: float) -> RobotObservation:
    """Drive ``robot`` through the contract: capabilities once, then observe once.

    ``apply`` is not called; scenario inputs do not exist yet. The caller records
    the returned observation. Each call waits at most ``timeout_s`` seconds.
    """
    try:
        capabilities = _call_robot(name, "capabilities", robot.capabilities, timeout_s)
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
        observation = _call_robot(name, "observe", robot.observe, timeout_s)
    except Exception as exc:
        raise VerificationExecutionError(f"Robot {name!r} observe() failed: {exc}") from exc
    if not isinstance(observation, RobotObservation):
        raise VerificationExecutionError(
            f"Robot {name!r} observe() did not return a RobotObservation "
            f"(got {type(observation).__name__})."
        )
    try:
        validate_observation_values(observation)
    except RobotSchemaError as exc:
        raise VerificationExecutionError(f"Robot {name!r} observe() returned {exc}") from exc
    return observation


def _resolve_sim(name: str) -> tuple[Simulator, SimInfo]:
    """Return a new simulator for ``name`` and where it comes from, through livingproof-sim."""
    try:
        return load_sim(name), describe_sim(name)
    except SimResolutionError as exc:
        raise VerificationExecutionError(f"Cannot resolve simulator {name!r}: {exc}") from exc


def _inspect_sim_ref(ref: str, *, source: str, require_version: bool) -> tuple[SimInfo, str]:
    """Resolve simulator metadata and verify version without importing the provider."""
    sim_id, expected_version = _parse_provider_ref(
        ref, source=source, require_version=require_version
    )
    try:
        info = describe_sim(sim_id)
    except SimResolutionError as exc:
        raise VerificationExecutionError(f"Cannot resolve simulator {sim_id!r}: {exc}") from exc
    if expected_version is not None and info.version != expected_version:
        raise VerificationExecutionError(
            f"Simulator {sim_id!r} ({info.distribution}) is installed at version "
            f"{info.version}, not {expected_version}."
        )
    return info, sim_id


def _resolve_sim_ref(
    ref: str, *, source: str, require_version: bool
) -> tuple[Simulator, SimInfo, str]:
    """Resolve a simulator reference (``<id>@<version>`` or ``<id>``) and verify version."""
    sim_id, expected_version = _parse_provider_ref(
        ref, source=source, require_version=require_version
    )
    if expected_version is not None:
        _inspect_sim_ref(ref, source=source, require_version=True)
    resolved_sim, sim_info = _resolve_sim(sim_id)
    return resolved_sim, sim_info, sim_id


# The world document fields that name it: run.json ``world.id`` and ``world.version``.
WORLD_NAME_FIELDS = ("id", "content_version")


def _world_problem(context: str, detail: str) -> VerificationExecutionError:
    return VerificationExecutionError(f"{context}: configuration 'trial.world' {detail}.")


def _sim_context(sim_name: str) -> str:
    return f"Cannot set up simulator {sim_name!r}"


@dataclass(frozen=True)
class _ResolvedWorld:
    """The resolved ``trial.world`` value and where its exact document bytes came from."""

    value: dict[str, Any] | None
    source_path: Path | None = None
    raw_bytes: bytes | None = None


def _resolve_trial_world(
    trial: dict[str, Any],
    context: str,
    base_dir: Path | None,
    catalog: Catalog | None = None,
) -> _ResolvedWorld:
    """Resolve ``trial.world`` and keep its source path or exact bytes for run recording."""
    if "world" not in trial or trial["world"] is None:
        return _ResolvedWorld(None)
    world = trial["world"]
    problem = _world_shape_problem(world)
    if problem is not None:
        raise _world_problem(context, problem)
    if "document" not in world:
        raw, passed = _load_installed_world(world, context, catalog)
        return _ResolvedWorld(passed, raw_bytes=raw)
    path, raw, passed = _load_world_document_with_bytes(world, context, base_dir)
    return _ResolvedWorld(passed, source_path=path, raw_bytes=raw)


def _world_shape_problem(world: Any) -> str | None:
    """The shape error for ``trial.world``, or None when the object is usable."""
    if not isinstance(world, dict):
        return f"must be an object, got {type(world).__name__}"
    keys = set(world)
    named = keys == {"id", "version"}
    documented = "document" in keys and keys <= {"document", "id", "version"}
    if not named and not documented:
        return (
            "must be {id, version}, or {document} with optional id and version, "
            f"got {sorted(keys)}"
        )
    if documented and (not isinstance(world["document"], str) or not world["document"]):
        return "'document' must be a non-empty path string"
    for key in ("id", "version"):
        if key in world and (not isinstance(world[key], str) or not world[key]):
            return f"'{key}' must be a non-empty string"
    return None


def _parse_world_bytes(
    raw: bytes,
    world: dict[str, Any],
    context: str,
    source: str,
    *,
    key: str,
) -> dict[str, Any]:
    """Parse and validate world document bytes and return ``{spec, sha256}`` for ``sim.setup``."""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise _world_problem(context, f"{source} is not UTF-8 text: {exc}") from exc
    except ValueError as exc:
        raise _world_problem(context, f"invalid JSON in {source}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise _world_problem(
            context,
            f"{source} must be a JSON object, got {type(parsed).__name__}",
        )
    for field in WORLD_NAME_FIELDS:
        value = parsed.get(field)
        if not isinstance(value, str) or not value:
            raise WorldDocumentError(
                key,
                field,
                f"{context}: configuration 'trial.world' {source} must have a "
                f"non-empty string {field!r}, got {value!r}.",
            )
    mismatches: list[str] = []
    if "id" in world and world["id"] != parsed.get("id"):
        mismatches.append(f"id {world['id']!r} does not match the document id {parsed.get('id')!r}")
    if "version" in world and world["version"] != parsed.get("content_version"):
        mismatches.append(
            f"version {world['version']!r} does not match the document content_version "
            f"{parsed.get('content_version')!r}"
        )
    if mismatches:
        raise _world_problem(context, "; ".join(mismatches))
    passed: dict[str, Any] = {"spec": parsed, "sha256": hashlib.sha256(raw).hexdigest()}
    for field in ("id", "version"):
        if field in world:
            passed[field] = world[field]
    return passed


def _load_installed_world(
    world: dict[str, Any], context: str, catalog: Catalog | None = None
) -> tuple[bytes, dict[str, Any]]:
    """Read ``world`` (``{id, version}``) from the installed ``livingproof-worlds`` catalog."""
    if catalog is not None:
        extra = find_world(catalog, world["id"], world["version"])
        if extra is not None:
            raw_bytes = extra.raw
            passed = _parse_world_bytes(
                raw_bytes,
                world,
                context,
                f"world {world['id']}@{world['version']} from catalog path {extra.source}",
                key="trial.world",
            )
            return raw_bytes, passed
    try:
        worlds_pkg = importlib.import_module("livingproof_worlds")
    except ModuleNotFoundError as exc:
        if exc.name == "livingproof_worlds":
            raise _world_problem(
                context,
                f"cannot import livingproof-worlds ({exc}); install livingproof-worlds or provide 'document'",
            ) from exc
        raise
    world_bytes_fn = getattr(worlds_pkg, "world_bytes", None)
    if not callable(world_bytes_fn):
        raise _world_problem(
            context, "installed livingproof-worlds package does not provide world_bytes"
        )
    world_id = world["id"]
    world_version = world["version"]
    try:
        raw = world_bytes_fn(world_id, world_version)
    except LookupError as exc:
        detail = f"unknown world {world_id}@{world_version}: {exc}"
        available_fn = getattr(worlds_pkg, "available_worlds", None)
        if callable(available_fn):
            try:
                installed = sorted(available_fn())
            except Exception:  # noqa: BLE001 - best-effort diagnostic hint only
                installed = []
            if installed:
                names = ", ".join(
                    f"{entry[0]}@{entry[1]}"
                    if isinstance(entry, tuple) and len(entry) == 2
                    else str(entry)
                    for entry in installed
                )
                detail += f"; installed worlds: {names}"
        raise _world_problem(context, detail) from exc
    except OSError as exc:
        raise _world_problem(
            context,
            f"cannot read world {world_id}@{world_version} from livingproof-worlds: {exc}",
        ) from exc
    if not isinstance(raw, (bytes, bytearray)):
        raise _world_problem(
            context,
            f"livingproof-worlds returned {type(raw).__name__} instead of bytes for "
            f"{world_id}@{world_version}",
        )
    raw_bytes = bytes(raw)
    passed = _parse_world_bytes(
        raw_bytes,
        world,
        context,
        f"world {world_id}@{world_version} in livingproof-worlds",
        key="trial.world",
    )
    return raw_bytes, passed


def _load_world_document_with_bytes(
    world: dict[str, Any], context: str, base_dir: Path | None
) -> tuple[Path, bytes, dict[str, Any]]:
    """Read the configured world file and return ``(path, raw_bytes, passed)``."""
    path = _resolve_path(base_dir, world["document"], "trial.world.document")
    if not path.is_file():
        raise _world_problem(context, f"world document not found: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _world_problem(context, f"cannot read world document {path}: {exc}") from exc
    passed = _parse_world_bytes(
        raw,
        world,
        context,
        f"world document {path}",
        key="trial.world.document",
    )
    return path, raw, passed


def _check_duration(duration: Any, what: str) -> None:
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or not 0 < duration <= MAX_DURATION_S
    ):
        raise VerificationExecutionError(
            f"{what} must be a number greater than 0 and at most {MAX_DURATION_S}, "
            f"got {duration!r}."
        )


def _trial_profile(trial: dict[str, Any], key: str, base_dir: Path | None) -> dict[str, Any] | None:
    """The JSON object the configuration's ``trial.<key>`` path names, or None when unset."""
    if trial.get(key) is None:
        return None
    path = _resolve_path(base_dir, trial[key], f"trial.{key}")
    if not path.is_file():
        raise VerificationExecutionError(f"Configured {key} not found: {path}")
    document = _load_json(path, f"trial.{key}")
    if not isinstance(document, dict):
        raise VerificationExecutionError(f"Configured {key} {path} must be a JSON object.")
    return document


def _resolve_trial_profiles(
    trial: dict[str, Any],
    base_dir: Path | None,
    *,
    robot_ref: str | None,
    robot_from_config: bool,
    need_robot_profile: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load robot and configuration profiles from explicit paths or the installed robot package."""
    config_name = trial.get("configuration")
    if config_name is not None:
        if not isinstance(config_name, str):
            raise VerificationExecutionError(
                "Configuration 'trial.configuration' must be a string."
            )
        config_name = config_name.strip()
        if not config_name:
            raise VerificationExecutionError(
                "Configuration 'trial.configuration' must be a non-empty string."
            )
        if trial.get("configuration_profile") is not None:
            raise VerificationExecutionError(
                "Configuration must not set both 'trial.configuration' and "
                "'trial.configuration_profile'."
            )

    robot_profile = _trial_profile(trial, "robot_profile", base_dir)
    configuration_profile = _trial_profile(trial, "configuration_profile", base_dir)

    if config_name is not None:
        if robot_ref is None:
            raise VerificationExecutionError(
                "Configuration 'trial.configuration' requires 'trial.robot' (or --robot)."
            )
        source = "Configuration 'trial.robot'" if robot_from_config else "Robot"
        load_name, dist = _inspect_robot_ref(
            robot_ref, source=source, require_version=robot_from_config
        )
        if dist is None:
            _resolve_robot(load_name)
            raise VerificationExecutionError(
                f"Cannot resolve robot {robot_ref!r}: no distribution metadata."
            )
        robot_doc, robot_json_path = _read_dist_robot_profile(dist, robot_ref)
        configuration_profile = _load_dist_configuration_profile(
            dist, robot_ref, robot_doc, robot_json_path, config_name
        )
        if robot_profile is None:
            robot_profile = robot_doc
    elif need_robot_profile and robot_profile is None and robot_ref is not None:
        source = "Configuration 'trial.robot'" if robot_from_config else "Robot"
        load_name, dist = _inspect_robot_ref(
            robot_ref, source=source, require_version=robot_from_config
        )
        if dist is None:
            _resolve_robot(load_name)
        else:
            loaded = _find_dist_robot_profile(dist)
            if loaded is not None:
                robot_profile = loaded[0]
    return robot_profile, configuration_profile


def _resolve_trial_scenario(
    reference: str,
    trial: dict[str, Any],
    base_dir: Path | None,
    *,
    robot_profile: dict[str, Any] | None = None,
    configuration_profile: dict[str, Any] | None = None,
    catalog: Catalog | None = None,
) -> tuple[ResolvedScenario, _ResolvedWorld]:
    """Resolve the scenario from the configured world document and robot and configuration profiles.

    Returns the resolved scenario and the resolved world (carrying ``{spec, sha256}`` and its
    source path or bytes) it was resolved against, which is also what a simulator's ``setup`` is
    given.
    """
    context = f"Cannot resolve scenario {reference!r}"
    resolved_world = _resolve_trial_world(trial, context, base_dir, catalog)
    try:
        resolved = resolve_scenario(
            reference,
            world=resolved_world.value,
            robot_profile=(
                robot_profile
                if robot_profile is not None
                else _trial_profile(trial, "robot_profile", base_dir)
            ),
            configuration_profile=(
                configuration_profile
                if configuration_profile is not None
                else _trial_profile(trial, "configuration_profile", base_dir)
            ),
            catalog=catalog,
        )
    except ScenarioError as exc:
        raise VerificationExecutionError(f"Cannot resolve scenario {reference!r}: {exc}") from exc
    return resolved, resolved_world


def _trial_loop(trial: dict[str, Any]) -> tuple[float | None, dict[str, Any]]:
    """Return the checked ``trial.duration_s`` (or None) and ``trial.command`` (default ``{}``).

    Both are optional, and a null value is the same as absent. They are checked before any
    robot or simulator is resolved, so a bad value never reaches either.
    """
    duration = trial.get("duration_s")
    if duration is not None:
        _check_duration(duration, "Configuration 'trial.duration_s'")
    command = trial.get("command")
    if command is None:
        command = {}
    _check_command(command, "Configuration 'trial.command'")
    return duration, command


def _check_command(command: Any, source: str) -> None:
    """Refuse a trial command that is not a strict-JSON object matching the robot command schema.

    Run on the configured ``trial.command`` and on a scenario's command alike, before any
    robot or simulator is called, so a bad command is refused up front rather than at control().
    """
    if not isinstance(command, dict):
        raise VerificationExecutionError(
            f"{source} must be an object, got {type(command).__name__}."
        )
    try:
        json.dumps(command, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise VerificationExecutionError(f"{source} must be strict JSON: {exc}") from exc
    try:
        validate_command(command)
    except RobotSchemaError as exc:
        raise VerificationExecutionError(
            f"{source} does not match the livingproof-robot command schema: {exc}"
        ) from exc


class _ControlRecorder:
    """The robot as the simulator sees it: the robot wrapped by the verifier.

    The simulator closes the loop, so the verifier hands it this object instead of the robot.
    ``model()`` is asked of the robot once and cached. Every ``control`` call is counted,
    including one that raises. Targets from a successful call are kept with that call's own
    tick for the robot's observation MCAP. A robot failure is kept so the run can name the
    robot and the tick whatever the simulator does with the error (re-raise it as something
    else, or swallow it).

    With a world boundary to check (``boundary``), each call first checks the base position in
    that call's sensors. Once it is no longer strictly inside the region, the robot is not
    called: the recorder keeps ``EndRequest(end word, tick)`` and raises ``EndTrial`` with it.
    The first end is final: any later call is counted and answered with the same ``EndTrial``.
    A missing or non-finite position is kept as ``position_failure`` and raised, like a robot
    failure.

    The observation after the last planned call reaches no ``control`` call, so
    :meth:`check_final` checks it once the loop completed (Vera L1 on #82): a crossing there is
    kept as ``final_end`` and recorded as the trial's end word, with every observation kept.
    """

    def __init__(self, robot: ControllableRobot, name: str, timeout_s: float) -> None:
        self._robot = robot
        self._name = name
        self._timeout_s = timeout_s
        self._model: RobotModel | None = None
        self.calls = 0
        self.recorded: list[tuple[int, dict[str, Any]]] = []  # (the call's own tick, targets)
        self.failure: tuple[int, Exception] | None = None
        self.boundary: BoundaryPlan | None = None
        self.end: EndRequest | None = None
        self.position_failure: tuple[int, Exception] | None = None
        self.final_end: str | None = None
        self.start_failure: tuple[int, StartError] | None = None
        self._previous: tuple[float, float] | None = None
        self.live_session: LiveSession | None = None
        self.control_dt_s: float = 0.0

    def model(self) -> RobotModel:
        if self._model is None:
            self._model = _call_robot(self._name, "model", self._robot.model, self._timeout_s)
        return self._model

    def control(self, sensors: dict[str, Any], command: dict[str, Any]) -> dict[str, float]:
        self.calls += 1
        tick = self.calls
        if self.end is not None:
            raise EndTrial(self.end)
        if self.start_failure is not None:
            raise self.start_failure[1]
        live = self.live_session
        step_time_s = round((tick - 1) * self.control_dt_s, 9) if live is not None else 0.0
        plan = self.boundary
        if plan is not None and plan.boundary is not None:
            try:
                position = base_position(sensors)
            except PositionError as exc:
                self.position_failure = (tick, exc)
                raise
            edge = crossed_edge(plan.boundary, self._previous or position, position, plan.exit)
            if edge is not None and self._previous is None:
                # The first position is on or past an edge: an invalid start, not a robot result.
                failure = StartError(f"the trial starts on or past the boundary edge {edge!r}")
                self.start_failure = (tick, failure)
                raise failure
            if edge is not None:
                if live is not None:
                    live.enqueue_step(tick, step_time_s, _json_form(sensors))
                self.end = EndRequest(end_word(edge, plan.exit), tick)
                raise EndTrial(self.end)
            self._previous = position
        if live is not None:
            live.enqueue_step(tick, step_time_s, _json_form(sensors))
            stop = live.poll_stop(tick)
            if stop is not None:
                self.end = EndRequest(
                    stop.reason,
                    tick,
                    detail=f"{stop.evaluator_id}: {stop.check}",
                )
                raise EndTrial(self.end)
        try:
            targets = _call_robot(
                self._name,
                "control",
                lambda: self._robot.control(sensors, command),
                self._timeout_s,
            )
            if targets is not None and not isinstance(targets, Mapping):
                raise TypeError(
                    f"control() did not return a mapping of actuator targets "
                    f"(got {type(targets).__name__})"
                )
            validate_targets(targets or {}, self.model())
        except Exception as exc:
            self.failure = (tick, exc)
            raise
        self.recorded.append((tick, dict(targets or {})))
        return targets

    def check_final(self, sensors: Any) -> None:
        """Check the completed loop's last observation, which no ``control`` call received.

        Its tick is the one after the last call. A crossing is kept as ``final_end``; a missing
        or non-finite position is kept as ``position_failure``, as on any call.
        """
        plan = self.boundary
        if self.end is not None or plan is None or plan.boundary is None:
            return
        try:
            position = base_position(sensors)
        except PositionError as exc:
            self.position_failure = (self.calls + 1, exc)
            return
        edge = crossed_edge(plan.boundary, self._previous or position, position, plan.exit)
        if edge is not None:
            self.final_end = end_word(edge, plan.exit)


@dataclass
class _ClosedLoop:
    """The closed-loop plan for one trial: who drives it, how long, and with what command."""

    recorder: _ControlRecorder
    robot_name: str
    steps: int
    control_dt_s: float
    command: dict[str, Any]
    robot_model: dict[str, Any]

    def trial(self, name: str) -> dict[str, Any]:
        return {"name": name, "steps": self.steps, "command": self.command}

    def robot_observations(self) -> list[RobotObservation]:
        """One observation per successful control call: its targets and its own 1-based tick."""
        return [
            RobotObservation(
                time_s=round((tick - 1) * self.control_dt_s, 9),
                values={"tick": tick, "actuator_targets": targets},
            )
            for tick, targets in self.recorder.recorded
        ]


@dataclass
class _TrialState:
    """How a simulator trial executed, once it started (``run`` or ``run_with_robot``).

    ``error`` is the trial's execution error, or None. A trial that started is always
    recorded: with an error its ``trial.outcome`` is ERROR, never FAIL.
    """

    error: VerificationExecutionError | None = None

    def fail(self, problem: VerificationExecutionError, sim_name: str | None = None) -> None:
        """Keep ``problem`` as the trial's execution error so the trial is recorded as ERROR.

        With ``sim_name``, ``problem`` is a ``stop()`` failure. When the trial already
        failed, it is added to that error's message instead of replacing it.
        """
        if self.error is not None and sim_name is not None:
            cause = problem.__cause__ if problem.__cause__ is not None else problem
            problem = VerificationExecutionError(
                f"{str(self.error).rstrip('.')}; simulator {sim_name!r} stop() then also "
                f"failed: {cause}"
            )
        elif self.error is not None:
            return
        self.error = problem

    def outcome(self, loop: _ClosedLoop | None) -> str:
        """The recorded ``trial.outcome``: ERROR for an execution error, else PASS.

        This is how the trial executed, not how it was graded: the run verdict is the grade.
        """
        if self.error is not None:
            return TRIAL_ERROR
        return TRIAL_PASS

    def error_result(self, loop: _ClosedLoop | None) -> RunResult:
        """The execution error as livingproof-sim's ``RunResult``, for ``stop.json``.

        An open-loop trial plans no control ticks and makes no ``control`` call, so both
        counts are 0.
        """
        assert self.error is not None
        if loop is None:
            return RunResult(TrialEnd.EXECUTION_ERROR, 0, 0, None, str(self.error))
        return RunResult(
            TrialEnd.EXECUTION_ERROR,
            loop.steps,
            loop.recorder.calls,
            loop.recorder.end,
            str(self.error),
        )


def _json_form(value: Any) -> Any:
    """Return value as plain JSON data: tuples become lists and mappings plain dicts.

    A robot's model().to_config() may give its actuators or sensors as tuples (livingproof-robot's
    validate_model reads a tuple as a JSON array). The simulator gets the same data as JSON
    arrays, so livingproof-sim's validate_setup accepts it. Other values, including non-finite
    numbers the robot schema refuses, are left as they are.
    """
    if isinstance(value, Mapping):
        return {key: _json_form(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_form(item) for item in value]
    return value


def _plan_closed_loop(
    duration_s: float | None,
    command: dict[str, Any],
    sim: Simulator | None,
    robot: Robot | None,
    robot_name: str | None,
    timeout_s: float,
) -> _ClosedLoop | None:
    """Return the closed-loop plan, or None to keep the open-loop path unchanged.

    The loop is used only when ``trial.duration_s`` is set, the simulator is a
    ``ControlledSimulator`` (it has ``run_with_robot``) and the robot is a
    ``ControllableRobot`` (it has ``model`` and ``control``). Anything else is today's path.
    The robot's ``model()`` is called here, once, before the simulator is set up.
    """
    if (
        duration_s is None
        or sim is None
        or robot is None
        or not isinstance(sim, ControlledSimulator)
        or not isinstance(robot, ControllableRobot)
    ):
        return None
    recorder = _ControlRecorder(robot, robot_name, timeout_s)
    try:
        model = recorder.model()
        model_config = _json_form(model.to_config())
        control_dt_s = model_config["control_dt_s"]
    except Exception as exc:
        raise VerificationExecutionError(f"Robot {robot_name!r} model() failed: {exc}") from exc
    try:
        validate_model(model_config)
    except RobotSchemaError as exc:
        raise VerificationExecutionError(f"Robot {robot_name!r} model() returned {exc}") from exc
    if (
        isinstance(control_dt_s, bool)
        or not isinstance(control_dt_s, (int, float))
        or not math.isfinite(control_dt_s)
        or control_dt_s <= 0
    ):
        raise VerificationExecutionError(
            f"Robot {robot_name!r} model() control_dt_s must be a positive number, "
            f"got {control_dt_s!r}."
        )
    steps = round(duration_s / control_dt_s)
    if not 1 <= steps <= MAX_LOOP_TICKS:
        raise VerificationExecutionError(
            f"trial.duration_s {duration_s!r} with control_dt_s {control_dt_s!r} gives {steps} "
            f"control ticks; it must be between 1 and {MAX_LOOP_TICKS}."
        )
    return _ClosedLoop(
        recorder=recorder,
        robot_name=robot_name,
        steps=steps,
        control_dt_s=float(control_dt_s),
        command=command,
        robot_model=model_config,
    )


def _check_sim_contract(sim_name: str, setup_config: Any, trial: Any) -> None:
    """Refuse a setup config or trial that livingproof-sim's schemas refuse, before the simulator.

    The simulator checks what it is given on entry, and the verifier checks what it hands over,
    so a bad key fails here, up front, with the key named, and no simulator method is called.
    The error carries livingproof-sim's ContractValidationError (and its key) as its cause.
    """
    for what, document, validate in (
        ("setup config", setup_config, validate_setup),
        ("trial", trial, validate_trial),
    ):
        try:
            validate(document)
        except ContractValidationError as exc:
            where = f"key {exc.key!r}" if exc.key else "the document"
            raise VerificationExecutionError(
                f"The {what} for simulator {sim_name!r} does not match the livingproof-sim "
                f"schema ({where}): {exc}"
            ) from exc


def _run_trial(
    sim: Simulator | None,
    sim_name: str | None,
    setup_config: dict[str, Any],
    robot: Robot | None,
    robot_name: str | None,
    loop: _ClosedLoop | None = None,
    timeout_s: float = DEFAULT_ROBOT_CALL_TIMEOUT_S,
    state: _TrialState | None = None,
) -> tuple[RobotObservation | None, list[SimulationObservation] | None]:
    """Run one trial: ``sim.setup``, drive the robot, ``sim.run``, then always ``sim.stop``.

    ``stop`` runs even when ``setup``, the robot drive or ``run`` fails, so a
    partly started simulator is released.

    Without a simulator the robot (if any) is driven alone. The robot never
    receives the simulator, and the simulator only receives the robot's name.
    With a closed-loop plan, ``run`` is replaced by ``sim.run_with_robot``: the simulator
    calls the robot's ``control`` every control period and the verifier only records.
    A ``setup`` or robot-drive failure is a VerificationExecutionError that names the
    simulator and the step: the trial never started. Once ``run`` or ``run_with_robot``
    has been called the trial started, so its failure, a return that is not a list of
    ``SimulationObservation``, and a ``stop()`` failure are kept on ``state.error``
    instead, and the trial is recorded as ERROR.
    """
    if state is None:
        state = _TrialState()
    if sim is None:
        observation = _drive_robot(robot, robot_name, timeout_s) if robot is not None else None
        return observation, None

    # The one seam: what the simulator is handed is checked here, before any simulator call.
    trial_name = setup_config.get("trial")
    trial = loop.trial(trial_name) if loop is not None else {"name": trial_name}
    _check_sim_contract(sim_name or "", setup_config, trial)

    try:
        try:
            sim.setup(setup_config)
        except Exception as exc:
            raise VerificationExecutionError(
                f"Simulator {sim_name!r} setup() failed: {exc}"
            ) from exc
        observation = _drive_robot(robot, robot_name, timeout_s) if robot is not None else None
        # The trial starts here. From now on a failure is recorded, not raised.
        sim_observations: Any
        if loop is None:
            try:
                sim_observations = sim.run(trial)
            except Exception as exc:  # noqa: BLE001 - the started trial is recorded as ERROR
                problem = VerificationExecutionError(f"Simulator {sim_name!r} run() failed: {exc}")
                problem.__cause__ = exc
                state.fail(problem)
                sim_observations = []
        else:
            sim_observations = _run_closed_loop(sim, sim_name, trial, loop, state)
        if not isinstance(sim_observations, list) or not all(
            isinstance(item, SimulationObservation) for item in sim_observations
        ):
            state.fail(
                VerificationExecutionError(
                    f"Simulator {sim_name!r} run() did not return a list of "
                    f"SimulationObservation (got {type(sim_observations).__name__})."
                )
            )
            sim_observations = []
    except BaseException as failure:
        try:
            sim.stop()
        except Exception as stop_exc:
            # An interrupt has no message of its own, so name what happened instead.
            lead = str(failure).rstrip(".") or (
                f"Simulator {sim_name!r} was interrupted ({type(failure).__name__})"
            )
            raise VerificationExecutionError(
                f"{lead}; simulator {sim_name!r} stop() then also failed: {stop_exc}"
            ) from stop_exc
        raise
    try:
        sim.stop()
    except Exception as exc:  # noqa: BLE001 - the started trial is recorded as ERROR
        # The trial ran, so it is recorded: a stop() failure makes it ERROR.
        problem = VerificationExecutionError(f"Simulator {sim_name!r} stop() failed: {exc}")
        problem.__cause__ = exc
        state.fail(problem, sim_name)
    return observation, sim_observations


def _run_closed_loop(
    sim: ControlledSimulator,
    sim_name: str,
    trial: dict[str, Any],
    loop: _ClosedLoop,
    state: _TrialState,
) -> Any:
    """Hand the robot to ``sim.run_with_robot`` and classify how the loop ended.

    A robot ``control`` failure is an execution error, including when the simulator
    swallows it. Otherwise :func:`classify_run` decides. A completed trial returns the
    observations. An execution error is kept on ``state.error``, so the run folder is
    still written and the trial is recorded as ERROR.

    When the boundary check ended the trial, the simulator must return the observations up to
    the ending call; ``classify_run`` checks that and the trial is ``ended-early``, recorded with
    that end's word.
    """
    raised: BaseException | None = None
    observations: Any = None
    try:
        observations = sim.run_with_robot(trial, loop.recorder)
    except Exception as exc:  # noqa: BLE001 - classify_run needs whatever run_with_robot raised
        raised = exc
    if loop.recorder.failure is not None:
        # The simulator may have re-raised the robot's error or swallowed it. The verifier
        # is the trust anchor for the run, so a robot failure fails it either way.
        problem = _control_failure(loop)
        problem.__cause__ = raised
        state.fail(problem)
        return _observation_list(observations)
    if loop.recorder.position_failure is not None:
        tick, cause = loop.recorder.position_failure
        problem = VerificationExecutionError(
            f"Simulator {sim_name!r} gave no position the boundary check can use on tick "
            f"{tick}: {cause}"
        )
        problem.__cause__ = raised
        state.fail(problem)
        return _observation_list(observations)
    if loop.recorder.start_failure is not None:
        tick, cause = loop.recorder.start_failure
        problem = VerificationExecutionError(
            f"Simulator {sim_name!r} started the robot where the boundary check cannot run it "
            f"(tick {tick}): {cause}"
        )
        problem.__cause__ = cause
        state.fail(problem)
        return _observation_list(observations)
    result = classify_run(
        planned_steps=loop.steps,
        control_calls=loop.recorder.calls,
        ended=loop.recorder.end,
        raised=raised,
        observations=len(observations) if _is_observation_list(observations) else None,
    )
    if result.outcome == TrialEnd.COMPLETED and _is_observation_list(observations) and observations:
        loop.recorder.check_final(observations[-1].values)
        if loop.recorder.position_failure is not None:
            tick, cause = loop.recorder.position_failure
            problem = VerificationExecutionError(
                f"Simulator {sim_name!r} gave no position the boundary check can use in the "
                f"final observation (tick {tick}): {cause}"
            )
            problem.__cause__ = cause
            state.fail(problem)
            return observations
    if result.outcome in (TrialEnd.COMPLETED, TrialEnd.ENDED_EARLY):
        return observations
    problem = _loop_execution_error(sim_name, loop, raised, result.error)
    problem.__cause__ = raised
    state.fail(problem)
    return _observation_list(observations)


def _is_observation_list(observations: Any) -> bool:
    return isinstance(observations, list) and all(
        isinstance(item, SimulationObservation) for item in observations
    )


def _observation_list(observations: Any) -> list[SimulationObservation]:
    """What a failed loop returned, or an empty list when it is not a list."""
    if isinstance(observations, list) and all(
        isinstance(item, SimulationObservation) for item in observations
    ):
        return observations
    return []


def _loop_execution_error(
    sim_name: str,
    loop: _ClosedLoop,
    raised: BaseException | None,
    detail: str | None = None,
) -> VerificationExecutionError:
    """Build the execution-error for a closed loop.

    The simulator failed, it never called ``control``, or the call count was not the plan.
    After the boundary check ended the trial, the message is the one ``classify_run`` gives.
    """
    if loop.recorder.end is None and raised is None and loop.recorder.calls == loop.steps:
        return VerificationExecutionError(
            f"Simulator {sim_name!r} run_with_robot() failed: {detail or 'wrong observations'}"
        )
    if loop.recorder.end is not None:
        return VerificationExecutionError(
            f"Simulator {sim_name!r} run_with_robot() did not end the trial cleanly: "
            f"{detail or 'the run did not end where the verifier ended it'}"
        )
    if raised is not None:
        return VerificationExecutionError(
            f"Simulator {sim_name!r} run_with_robot() failed: {raised}"
        )
    if loop.recorder.calls == 0:
        return VerificationExecutionError(
            f"Simulator {sim_name!r} run_with_robot() never called control() on robot "
            f"{loop.robot_name!r}, so the loop was not closed."
        )
    return VerificationExecutionError(
        f"Simulator {sim_name!r} run_with_robot() called control() on robot "
        f"{loop.robot_name!r} {loop.recorder.calls} times, but the trial planned "
        f"{loop.steps} control ticks."
    )


def _control_failure(loop: _ClosedLoop) -> VerificationExecutionError:
    assert loop.recorder.failure is not None
    tick, cause = loop.recorder.failure
    return VerificationExecutionError(
        f"Robot {loop.robot_name!r} control() failed on tick {tick}: {cause}"
    )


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


def _observation_fields(observation: RobotObservation | SimulationObservation) -> dict[str, Any]:
    """Return the message fields: ``{time_s, values}``, plus ``step`` for a simulator."""
    if isinstance(observation, SimulationObservation):
        step = observation.step
        if isinstance(step, bool) or not isinstance(step, int) or step < 0:
            raise ValueError(f"step must be a non-negative integer, got {step!r}.")
        return {"step": step, "time_s": observation.time_s, "values": observation.values}
    return {"time_s": observation.time_s, "values": observation.values}


def _observation_payload(observation: RobotObservation | SimulationObservation) -> bytes:
    """Encode one observation as strict JSON. NaN and inf are refused."""
    fields = _observation_fields(observation)
    try:
        return json.dumps(fields, allow_nan=False).encode()
    except ValueError as exc:
        raise ValueError(f"observation values are not strict JSON: {exc}") from exc


def _observation_schema(with_step: bool) -> bytes:
    properties: dict[str, Any] = {
        "time_s": {"type": "number"},
        "values": {"type": "object"},
    }
    required = ["time_s", "values"]
    if with_step:
        properties = {"step": {"type": "integer", "minimum": 0}, **properties}
        required = ["step", *required]
    return json.dumps({"type": "object", "properties": properties, "required": required}).encode()


def _write_observation_mcap(
    observations: list[RobotObservation] | list[SimulationObservation],
    path: Path,
    *,
    topic: str = ROBOT_TOPIC,
    schema_name: str = ROBOT_SCHEMA,
) -> Path:
    """Write each observation as one JSON message in an MCAP file at ``path``.

    One schema (``jsonschema``) and one channel (``topic``, JSON). Robot
    observations are ``{time_s, values}``; simulator observations add ``step``.
    ``log_time`` and ``publish_time`` are ``time_s`` in nanoseconds, so the file
    does not depend on the wall clock. Times and payloads are checked before
    any byte is written.
    """
    prepared = [
        (_observation_time_ns(item.time_s), _observation_payload(item)) for item in observations
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    schema = _observation_schema(schema_name == SIM_SCHEMA)
    with path.open("wb") as handle:
        writer = Writer(handle)
        writer.start()
        schema_id = writer.register_schema(
            name=schema_name,
            encoding="jsonschema",
            data=schema,
        )
        channel_id = writer.register_channel(
            topic=topic,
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


def _trial_evidence_path(trial_name: str) -> str:
    """Return the manifest-relative path of the one driven trial's evidence file.

    The file is ``trials/<name>/trial.json`` beside the manifest. ``name`` is the
    trial this run is driving, the same value ``run.json`` stores as ``trial.name``.
    """
    return f"trials/{trial_name}/trial.json"


def _generated_manifest(trial_name: str) -> dict[str, Any]:
    """The evidence manifest the verifier generates before any scenario or trial is added.

    ``format`` is the evidence format the evaluators read and ``id`` is the resolved
    ``trial.name``, which evaluators use as the run's id. Nothing else is configured.
    """
    return {"format": EVIDENCE_MANIFEST_FORMAT, "id": trial_name}


def _manifest_for_named_trial(
    generated: dict[str, Any], trial_name: str, evidence: dict[str, Any]
) -> dict[str, Any]:
    """Return the generated manifest with the one driven trial filled in.

    Other fields stay. Top-level ``trial`` is ``name``, plus ``path``, ``sha256``
    and, when ``evidence`` includes it, ``outcome``.
    """
    recorded = copy.deepcopy(generated)
    recorded["trial"] = {"name": trial_name, **evidence}
    return recorded


# A closed-loop trial that returns ran for its planned duration: ``control()`` was
# called exactly ``round(duration_s / control_dt_s)`` times, or the run failed earlier.
# Run Integrity's runner vocabulary calls that ending ``time_limit`` (stop reason
# ``time-limit``). It is recorded only for that successful closed loop.
CLOSED_LOOP_END = "time_limit"

# The recorded ``trial.outcome`` of a simulator trial (robot-capability-specs run
# manifest), how the trial executed: PASS when it ran as planned and ERROR when it could
# not run as planned. ERROR is a test-system
# status, never a robot grade. The run verdict, not this, is how the run was graded.
TRIAL_PASS = "PASS"
TRIAL_ERROR = "ERROR"


def _trial_end(loop: _ClosedLoop | None, trial_error: Exception | None) -> str | None:
    """The trial file's ``end``: the boundary end word, else ``time_limit``, for a closed loop.

    A closed loop the boundary check ended records ``mission-done`` or ``left-world``, including
    when only the final observation crossed; one that ran its planned duration inside the region
    records ``time_limit``. Other trials record no ``end``.
    """
    if loop is None or trial_error is not None:
        return None
    if loop.recorder.end is not None:
        return loop.recorder.end.reason
    return loop.recorder.final_end or CLOSED_LOOP_END


def _trial_evidence_bytes(
    observations: list[SimulationObservation], *, end: str | None = None
) -> bytes:
    """Encode the simulator observations for the trial this run drove.

    Each record is ``step``, ``time_s`` and ``values``. With ``end`` set, the file
    is a JSON object ``{"end", "observations"}``. Without it, the file is the list
    of records and carries no ending: an open-loop simulator trial, including one
    with no ``trial.duration_s``, does not say why it stopped.
    """
    try:
        records = [_observation_fields(item) for item in observations]
        payload: Any = records if end is None else {"end": end, "observations": records}
        return (json.dumps(payload, indent=2, allow_nan=False) + "\n").encode()
    except (TypeError, ValueError) as exc:
        raise VerificationExecutionError(f"Cannot record trial evidence: {exc}") from exc


def _record_driven_trial(
    writer: RunWriter,
    scratch: Path,
    generated: dict[str, Any],
    trial_name: str,
    observations: list[SimulationObservation],
    *,
    end: str | None = None,
    outcome: str | None = None,
) -> Path:
    """Record the driven trial and return the evidence manifest path inside the run.

    The recorded manifest's ``trial`` carries the trial name, the manifest-relative
    path of the evidence file, and the sha256 of that file. ``end``, when set, is the
    trial file's ``end``. ``outcome``, when set, is ``trial.outcome`` (PASS, FAIL or
    ERROR for a closed loop). Evaluators receive this recorded manifest. The name is
    the trial this run is driving; nothing here reads ``run.json`` for it.
    """
    relative = _trial_evidence_path(trial_name)
    evidence_src = scratch / "trial-evidence" / "trial.json"
    evidence_src.parent.mkdir(parents=True, exist_ok=True)
    evidence_src.write_bytes(_trial_evidence_bytes(observations, end=end))
    evidence: dict[str, Any] = {
        "path": relative,
        "sha256": _sha256_file(evidence_src),
    }
    if outcome is not None:
        evidence["outcome"] = outcome
    recorded = _manifest_for_named_trial(generated, trial_name, evidence)
    manifest = _record_manifest(writer, scratch, recorded)
    manifest_dir = PurePosixPath(manifest.path).parent.as_posix()
    _add(
        writer,
        evidence_src,
        ROLE_FILE,
        title="Simulator trial record",
        description=(
            "The simulator's observations for the trial, as JSON, which the evidence manifest "
            "points to."
        ),
        dest=f"{manifest_dir}/{relative}",
    )
    return writer.folder / manifest.path


def _record_manifest(writer: RunWriter, scratch: Path, recorded: dict[str, Any]) -> Artifact:
    """Write ``recorded`` as the run's evidence manifest and list it in the run."""
    rewritten = scratch / "evidence-manifest" / EVIDENCE_MANIFEST_FILE
    rewritten.parent.mkdir(parents=True, exist_ok=True)
    try:
        rewritten.write_text(
            json.dumps(recorded, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    except (TypeError, ValueError) as exc:
        raise VerificationExecutionError(f"Cannot record the evidence manifest: {exc}") from exc
    return _add(
        writer,
        rewritten,
        ROLE_EVIDENCE_MANIFEST,
        title="Evidence manifest",
        description=(
            "The manifest the evaluators were given, as JSON: the trial, and the scenario and "
            "world it resolved. Deprecated: run.json carries the same facts."
        ),
    )


def _manifest_with_scenario(
    generated: dict[str, Any], scenario: ResolvedScenario | None
) -> dict[str, Any]:
    """The generated manifest with the resolved scenario recorded in it.

    ``scenario``, ``parameters`` and ``world`` (its ``id``, ``version`` and ``sha256``) are set
    from the resolution. Without a scenario it is the manifest unchanged.
    """
    if scenario is None:
        return generated
    recorded = copy.deepcopy(generated)
    fields = scenario.record()
    recorded["scenario"] = fields["scenario"]
    recorded["parameters"] = fields["parameters"]
    recorded["world"] = fields["world"]
    # The sha256 of the scenario spec copy recorded in the run (scenario/parameters.json), so an
    # evaluator grading while the run is written, before run.json exists, can check that copy
    # (livingproof-evaluator-scenario#276).
    recorded["scenario_spec"] = {
        "sha256": hashlib.sha256(scenario.spec or spec_bytes(fields["scenario"])).hexdigest()
    }
    return recorded


def _provenance_config(config: dict[str, Any]) -> dict[str, Any]:
    provenance_cfg = config.get("provenance")
    if provenance_cfg is not None and not isinstance(provenance_cfg, dict):
        raise VerificationExecutionError("Configuration 'provenance' must be an object.")
    return provenance_cfg or {}


def _build_provenance(
    *,
    config_ref: str,
    config_sha256: str,
    provenance_cfg: dict[str, Any],
    commit: str | None,
    ci_run_url: str | None,
    completed_at: str,
    robot_name: str | None,
    sim_name: str | None,
    sim_info: SimInfo | None,
    installed_package_records: list[dict[str, str]] | None,
) -> dict[str, Any]:
    provenance: dict[str, Any] = {
        "verifier_version": __version__,
        "config_ref": config_ref,
        "config_sha256": config_sha256,
        "commit": provenance_value(commit, provenance_cfg.get("commit")),
        "completed_at": completed_at,
        "ci_run_url": provenance_value(ci_run_url, provenance_cfg.get("ci_run_url")),
    }
    image = image_provenance()
    if image is not None:
        provenance["image"] = image
    if robot_name is not None:
        provenance["robot"] = _robot_provenance(robot_name)
    if sim_info is not None:
        provenance["simulator"] = {
            "name": sim_name,
            "distribution": sim_info.distribution,
            "version": sim_info.version,
            "entry_point": sim_info.entry_point,
        }
    packages = livingproof_packages(
        in_image=image is not None, installed_records=installed_package_records
    )
    if packages:
        provenance["packages"] = packages
    if installed_package_records is not None:
        provenance["installed_packages"] = installed_package_records
    return provenance


def _record_unsupported_run(
    *,
    output_dir: Path,
    config_ref: str,
    config_sha256: str,
    provenance_cfg: dict[str, Any],
    manifest_doc: dict[str, Any],
    trial_name: str,
    resolved_scenario: ResolvedScenario,
    scenario_world: _ResolvedWorld,
    unmet_preconditions: list[dict[str, Any]],
    robot_name: str | None,
    sim_name: str | None,
    sim_info: SimInfo | None,
    commit: str | None,
    ci_run_url: str | None,
    installed_package_records: list[dict[str, str]] | None,
) -> RunOutcome:
    """Record an ``UNSUPPORTED`` run before any robot, simulator, or evaluator executes."""
    run_id = uuid7()
    started_at = _utc_now()
    output_root = output_dir.resolve()
    run_world = scenario_world.value
    world_sha256 = (
        run_world["sha256"] if isinstance(run_world, dict) and "spec" in run_world else None
    )
    with tempfile.TemporaryDirectory(prefix="livingproof-verifier-") as scratch_name:
        scratch = Path(scratch_name)
        writer = RunWriter(scratch / "run", run_id=run_id)
        generated = _manifest_with_scenario(manifest_doc, resolved_scenario)
        generated["preconditions"] = [dict(item) for item in unmet_preconditions]
        generated["trials"] = {"results": []}
        _record_manifest(writer, scratch, generated)
        named_inputs = _record_scenario_inputs(
            writer,
            scratch,
            resolved_scenario,
            scenario_world.source_path,
            world_sha256,
            run_world.get("spec") if isinstance(run_world, dict) else None,
            world_bytes=scenario_world.raw_bytes,
        )
        completed_at = _utc_now()
        provenance = _build_provenance(
            config_ref=config_ref,
            config_sha256=config_sha256,
            provenance_cfg=provenance_cfg,
            commit=commit,
            ci_run_url=ci_run_url,
            completed_at=completed_at,
            robot_name=robot_name,
            sim_name=sim_name,
            sim_info=sim_info,
            installed_package_records=installed_package_records,
        )
        try:
            writer.finish(
                trial=trial_name,
                verdict="UNSUPPORTED",
                started_at=started_at,
                provenance=provenance,
                scenario=named_inputs.get("scenario"),
                world=named_inputs.get("world"),
                preconditions=unmet_preconditions,
            )
            stored = save_run(output_root, scratch / "run")
        except (OSError, ValueError) as exc:
            raise VerificationExecutionError(f"Cannot write the run result: {exc}") from exc
    result_path = stored / "run.json"
    run_result = json.loads(result_path.read_text(encoding="utf-8"))
    return RunOutcome(
        run_id=run_id, verdict="UNSUPPORTED", result_path=result_path, result=run_result
    )


def _media_files(root: Path) -> dict[str, tuple[int, int, str]]:
    """Each regular file under ``root`` (relative POSIX path): its size, mtime_ns and sha256.

    The mtime makes a rewrite with identical bytes count as a new file.
    """
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            relative = path.relative_to(root).as_posix()
            files[relative] = (stat.st_size, stat.st_mtime_ns, _sha256_file(path))
    return files


def _media_request(
    enabled: bool, configured: str | None
) -> tuple[Path | None, dict[str, tuple[int, int, str]], tempfile.TemporaryDirectory | None]:
    """The simulator's ``media_dir``, the files already in it, and any scratch to clean up."""
    if not enabled:
        return None, {}, None
    if configured is not None:
        root = Path(configured)
        return root, _media_files(root), None
    scratch = tempfile.TemporaryDirectory(prefix="livingproof-verifier-media-")
    return Path(scratch.name), {}, scratch


def _start_host_health(output_root: Path) -> HostHealthSampler | None:
    """Start advisory host-vitals sampling. Returns None if it cannot start; never raises."""
    try:
        sampler = HostHealthSampler(output_root)
        sampler.start()
        return sampler
    except Exception:  # noqa: BLE001 - host vitals never fail or alter the run
        return None


def _stop_host_health(sampler: HostHealthSampler | None) -> None:
    """Stop advisory host-vitals sampling. Never raises."""
    if sampler is None:
        return
    with contextlib.suppress(Exception):  # host vitals never fail or alter the run
        sampler.stop()


def _observation_log_times(
    sim_observations: list[SimulationObservation] | None,
    robot_observations: list[RobotObservation],
) -> list[int]:
    """The MCAP ``log_time`` values of the recorded observations, for clock alignment."""
    source: list[Any] = list(sim_observations) if sim_observations else list(robot_observations)
    times = []
    for item in source:
        try:
            times.append(_observation_time_ns(item.time_s))
        except (ValueError, TypeError, AttributeError):
            continue
    return times


def _prepare_host_health(
    sampler: HostHealthSampler | None,
    scratch: Path,
    sim_observations: list[SimulationObservation] | None,
    robot_observations: list[RobotObservation],
) -> Path | None:
    """Write ``observation/host-health.json``'s content into scratch. Never raises.

    Returns the scratch file, or None when it could not be written; the gap is then
    the file's absence from the run.
    """
    if sampler is None:
        return None
    try:
        document = sampler.document(_observation_log_times(sim_observations, robot_observations))
        path = scratch / "host-health" / "host-health.json"
        write_document(path, document)
        return path
    except Exception:  # noqa: BLE001 - host vitals never fail or alter the run
        return None


def _record_host_health(writer: RunWriter, source: Path) -> None:
    """Record host-health.json under ``observation/``. Never raises."""
    try:
        writer.add_file(
            source,
            ROLE_FILE,
            title="Host health",
            description=(
                "Host/runtime vitals (CPU, memory and disk) sampled at the start, every 0.5 s "
                "during the trial, and at the end, as livingproof-host-health/1 JSON. Advisory "
                "only: it never changes a verdict."
            ),
            dest=HOST_HEALTH_PATH,
        )
    except Exception:  # noqa: BLE001 - host vitals never fail or alter the run
        return


def _record_media(
    writer: RunWriter, root: Path, before: dict[str, tuple[int, int, str]], trial_name: str
) -> None:
    """Record each video the simulator added or rewrote in ``root`` during the trial.

    The path is livingproof-results' default layout for role ``video``,
    ``video/<name>``. Other new files are not recorded; one line on stderr
    names them.
    """
    skipped = []
    for relative, state in _media_files(root).items():
        if before.get(relative) == state:
            continue
        source = root / relative
        if not media_type_for(source).startswith("video/"):
            skipped.append(relative)
            continue
        _add(
            writer,
            source,
            ROLE_VIDEO,
            title="Trial video",
            description=f"Video of the trial recorded by the simulator, as {source.name}.",
            dest=f"video/{relative}",
        )
    if skipped:
        click.echo(
            f"livingproof-verifier: trial {trial_name!r} media not recorded (not video/*): "
            + ", ".join(skipped),
            err=True,
        )


def _check(schema: str, record: dict[str, Any]) -> None:
    try:
        check_record(schema, record)
    except RecordSchemaError as exc:
        raise VerificationExecutionError(f"Cannot record {exc.schema}: {exc}") from exc


def _stage_recorded_inputs(
    scratch: Path,
    resolved_scenario: ResolvedScenario | None,
    world_source: Path | None,
    world_sha256: str | None,
    world_bytes: bytes | None,
) -> dict[str, dict[str, str]] | None:
    """Write the scenario spec and world copies for live evaluators, before the trial runs.

    The files are the bytes the run records later as scenario/parameters.json and
    world/world.json, and each is returned with its absolute path and sha256. None when the
    trial has no scenario.
    """
    if resolved_scenario is None:
        return None
    scenario_ref = resolved_scenario.record()["scenario"]
    staged = scratch / "recorded-inputs"
    spec = staged / "scenario" / SCENARIO_SPEC_FILE
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_bytes(resolved_scenario.spec or spec_bytes(scenario_ref))
    inputs: dict[str, dict[str, str]] = {
        "scenario": {"path": str(spec), "sha256": _sha256_file(spec)}
    }
    if world_source is not None or world_bytes is not None:
        world = staged / "world" / WORLD_FILE
        world.parent.mkdir(parents=True, exist_ok=True)
        if world_source is not None:
            shutil.copyfile(world_source, world)
        else:
            assert world_bytes is not None
            world.write_bytes(world_bytes)
        if _sha256_file(world) != world_sha256:
            label = world_source if world_source is not None else "installed world"
            raise VerificationExecutionError(
                f"World document {label} changed while the run was starting."
            )
        inputs["world"] = {"path": str(world), "sha256": _sha256_file(world)}
    return inputs


def _record_scenario_inputs(
    writer: RunWriter,
    scratch: Path,
    resolved_scenario: ResolvedScenario | None,
    world_source: Path | None,
    world_sha256: str | None,
    world_document: Any,
    world_bytes: bytes | None = None,
) -> dict[str, dict[str, str]]:
    """Copy the scenario spec, optional description, and world document into the run.

    Each copy is listed in ``run.json`` with its sha256: the spec as
    ``scenario/parameters.json`` (role ``x-scenario-spec``), the description (when
    present) as ``scenario/description.json`` (role ``x-scenario-description``), and the
    world as ``world/world.json`` (role ``x-world``). A run can then be read without
    trusting the catalog to still hold those versions. The world copy must hold the bytes
    the run read; a file that changed since it was read is an execution error.

    Returns the top-level ``run.json`` fields that name them, each ``{id, version, sha256}``
    with the sha256 of the copy as listed: ``scenario`` when there is a scenario, ``world``
    when the world document was copied.
    """
    named: dict[str, dict[str, str]] = {}
    if resolved_scenario is not None:
        scenario_ref = resolved_scenario.record()["scenario"]
        spec = scratch / "scenario-spec" / SCENARIO_SPEC_FILE
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_bytes(resolved_scenario.spec or spec_bytes(scenario_ref))
        spec_artifact = _add(
            writer,
            spec,
            ROLE_SCENARIO_SPEC,
            title="Scenario spec",
            description=(
                "The scenario spec the run resolved, as JSON, copied byte for byte from the "
                "installed scenario catalog."
            ),
            dest=f"scenario/{SCENARIO_SPEC_FILE}",
        )
        if resolved_scenario.source == "extra":
            raw_description = resolved_scenario.description
        else:
            raw_description = description_bytes(scenario_ref)
        if raw_description is not None:
            desc = scratch / "scenario-spec" / SCENARIO_DESCRIPTION_FILE
            desc.write_bytes(raw_description)
            _add(
                writer,
                desc,
                ROLE_SCENARIO_DESCRIPTION,
                title="Scenario description",
                description=(
                    "The human-readable mission and world description for the scenario, as JSON, "
                    "copied byte for byte from the installed scenario catalog."
                ),
                dest=f"scenario/{SCENARIO_DESCRIPTION_FILE}",
            )
        scenario_id, scenario_version = scenario_ref.split("@", 1)
        named["scenario"] = {
            "id": scenario_id,
            "version": scenario_version,
            "sha256": spec_artifact.sha256,
        }
    if world_source is not None or world_bytes is not None:
        world = scratch / "world" / WORLD_FILE
        world.parent.mkdir(parents=True, exist_ok=True)
        if world_source is not None:
            try:
                shutil.copyfile(world_source, world)
            except OSError as exc:
                raise VerificationExecutionError(
                    f"Cannot copy world document {world_source}: {exc}"
                ) from exc
        else:
            assert world_bytes is not None
            world.write_bytes(world_bytes)
        if _sha256_file(world) != world_sha256:
            label = world_source if world_source is not None else "installed world"
            raise VerificationExecutionError(
                f"World document {label} changed while the run was starting."
            )
        world_artifact = _add(
            writer,
            world,
            ROLE_WORLD,
            title="World document",
            description="The world document the trial read, as JSON, copied byte for byte.",
            dest=f"world/{WORLD_FILE}",
        )
        world_name = _world_name(resolved_scenario, world_document)
        if world_name is not None:
            named["world"] = {**world_name, "sha256": world_artifact.sha256}
    return named


def _format_number(value: float) -> str:
    """Format a finite JSON number cleanly for human-readable run context."""
    if isinstance(value, float) and value == 0.0:
        return "0"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


def _md_code(value: str) -> str:
    """Wrap a single-line value in a CommonMark inline code span safely."""
    single_line = " ".join(value.splitlines())
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", single_line)), default=0)
    fence = "`" * (longest + 1)
    if (
        single_line.startswith("`")
        or single_line.endswith("`")
        or (single_line.startswith(" ") and single_line.endswith(" ") and single_line.strip())
    ):
        return f"{fence} {single_line} {fence}"
    return f"{fence}{single_line}{fence}"


def _describe_command(command: Mapping[str, Any]) -> str:
    """Summarize a validated robot command object without inventing criteria."""
    if not command or "velocity_command" not in command:
        return (
            "empty command ({}; the robot command schema treats an absent velocity_command "
            "as [0, 0, 0] in m/s and rad/s)"
        )
    vx, vy, wz = command["velocity_command"]
    fx, fy, fw = _format_number(vx), _format_number(vy), _format_number(wz)
    return (
        f"velocity_command [{fx}, {fy}, {fw}] "
        f"(forward {fx} m/s, sideways {fy} m/s, turn rate {fw} rad/s in the robot base frame)"
    )


def _direct_command_description(
    *,
    trial_name: str,
    command: Mapping[str, Any],
    duration_s: float | None,
    world_name: Mapping[str, str] | None,
    robot_name: str | None,
    sim_name: str | None,
    closed_loop_steps: int | None,
    control_dt_s: float | None,
) -> dict[str, Any]:
    """Build ``scenario/description.json`` for a direct-command run without a named scenario."""
    sentences = [
        (
            f"No named scenario was selected. The verifier ran trial '{trial_name}' with a direct "
            f"command: {_describe_command(command)}."
        )
    ]
    if duration_s is not None:
        sentences.append(f"Planned duration: {_format_number(duration_s)} s.")
    if closed_loop_steps is not None and control_dt_s is not None:
        sentences.append(
            f"Planned closed-loop control: {closed_loop_steps} calls at "
            f"{_format_number(control_dt_s)} s period."
        )
    if world_name is not None:
        sentences.append(f"World: {world_name['id']}@{world_name['version']}.")
    if robot_name is not None:
        sentences.append(f"Robot: {robot_name}.")
    if sim_name is not None:
        sentences.append(f"Simulator: {sim_name}.")
    sentences.append(
        "Commanded motion is the requested input, not a measured speed or pass/fail criterion."
    )
    return {
        "$comment": (
            "Generated by livingproof-verifier from the trial configuration because no named "
            "scenario was selected."
        ),
        "format": DIRECT_COMMAND_DESCRIPTION_FORMAT,
        "mission": {
            "title": f"Direct command trial: {trial_name}",
            "description": " ".join(sentences),
        },
    }


def _direct_command_review_instructions(
    *,
    trial_name: str,
    command: Mapping[str, Any],
    duration_s: float | None,
    world_name: Mapping[str, str] | None,
    robot_name: str | None,
    sim_name: str | None,
    closed_loop_steps: int | None,
    control_dt_s: float | None,
) -> str:
    """Build Markdown review instructions for a direct-command run without a named scenario."""
    heading_trial = " ".join(trial_name.splitlines())
    lines = [
        f"# Review instructions for direct-command trial: {heading_trial}",
        "",
        (
            "No named scenario was selected for this run. Review the recorded evidence below "
            "against the requested input."
        ),
        "",
        "## Requested input",
        "",
        f"- Trial: {_md_code(trial_name)}",
        f"- Command: {_describe_command(command)}",
        (
            f"- Planned duration: {_md_code(_format_number(duration_s))} s"
            if duration_s is not None
            else "- Planned duration: not specified"
        ),
    ]
    if closed_loop_steps is not None and control_dt_s is not None:
        lines.append(
            f"- Planned control loop: {_md_code(str(closed_loop_steps))} calls at "
            f"{_md_code(_format_number(control_dt_s))} s period"
        )
    if world_name is not None:
        world_ref = f"{world_name['id']}@{world_name['version']}"
        lines.append(f"- World: {_md_code(world_ref)}")
    if robot_name is not None:
        lines.append(f"- Robot: {_md_code(robot_name)}")
    if sim_name is not None:
        lines.append(f"- Simulator: {_md_code(sim_name)}")
    lines.extend(
        [
            "",
            "## What to review",
            "",
            (
                "1. Check that the run metadata and recorded provenance match the intended robot, "
                "simulator, world, commit, and configuration."
            ),
            (
                "2. Watch the trial video (when recorded) alongside the requested command, looking "
                "for falls, unintended contacts, unexpected turns, or stalls."
            ),
            (
                "3. Inspect the recorded robot and simulator observation files (MCAP, when "
                "recorded) to compare actual motion, timing, and contacts against the requested "
                "command. A commanded velocity is an input request, not a pass/fail requirement "
                "unless an evaluator explicitly grades it."
            ),
            (
                "4. Review each evaluator result separately and note which checks ran, which checks "
                "were skipped or inconclusive, and which behaviors were not graded."
            ),
            (
                "5. Keep an evaluated `FAIL` distinct from a missing, stopped, or `INCONCLUSIVE` "
                "check, and do not read any recorded result as safety certification."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _record_direct_command_context(
    writer: RunWriter,
    scratch: Path,
    *,
    trial_name: str,
    command: Mapping[str, Any],
    duration_s: float | None,
    world_name: Mapping[str, str] | None,
    robot_name: str | None,
    sim_name: str | None,
    closed_loop_steps: int | None,
    control_dt_s: float | None,
) -> None:
    """Record description JSON and Markdown review instructions for a direct-command run."""
    context_dir = scratch / "direct-command"
    context_dir.mkdir(parents=True, exist_ok=True)
    desc_doc = _direct_command_description(
        trial_name=trial_name,
        command=command,
        duration_s=duration_s,
        world_name=world_name,
        robot_name=robot_name,
        sim_name=sim_name,
        closed_loop_steps=closed_loop_steps,
        control_dt_s=control_dt_s,
    )
    desc_path = context_dir / SCENARIO_DESCRIPTION_FILE
    desc_path.write_text(json.dumps(desc_doc, indent=2) + "\n", encoding="utf-8")
    _add(
        writer,
        desc_path,
        ROLE_SCENARIO_DESCRIPTION,
        title="Scenario description",
        description=(
            "The requested motion and trial context for this direct-command run, as JSON, "
            "generated by the verifier from the trial configuration."
        ),
        dest=f"scenario/{SCENARIO_DESCRIPTION_FILE}",
    )
    if not _HAS_REVIEW_INSTRUCTIONS_ROLE:
        return
    guide_text = _direct_command_review_instructions(
        trial_name=trial_name,
        command=command,
        duration_s=duration_s,
        world_name=world_name,
        robot_name=robot_name,
        sim_name=sim_name,
        closed_loop_steps=closed_loop_steps,
        control_dt_s=control_dt_s,
    )
    guide_path = context_dir / DIRECT_COMMAND_REVIEW_INSTRUCTIONS_FILE
    guide_path.write_text(guide_text, encoding="utf-8")
    _add(
        writer,
        guide_path,
        ROLE_REVIEW_INSTRUCTIONS,
        title="Direct-command review instructions",
        description="How to review the recorded evidence for this direct-command trial.",
        dest=f"review-instructions/{DIRECT_COMMAND_REVIEW_INSTRUCTIONS_FILE}",
    )


def _world_name(
    resolved_scenario: ResolvedScenario | None, world_document: Any
) -> dict[str, str] | None:
    """The world's ``id`` and ``version``: the resolved scenario's, else the document's own.

    The document's ``id`` and ``content_version`` name it. Both were checked when the
    document was read (``WorldDocumentError`` otherwise).
    """
    if resolved_scenario is not None:
        world = resolved_scenario.record()["world"]
        return {"id": world["id"], "version": world["version"]}
    if not isinstance(world_document, dict):
        return None
    return {"id": world_document["id"], "version": world_document["content_version"]}


def _record_boundary_check(writer: RunWriter, scratch: Path, plan: BoundaryPlan) -> None:
    """List how the boundary check applied as ``boundary-check.json`` (role ``x-boundary-check``).

    ``{"status", "reason"}``: ``checked``; ``undeclared`` (the run is INCONCLUSIVE) with why; or
    ``not-applicable`` with why (no world, or an open-loop trial). It never names an edge.
    """
    record = plan.record()
    _check(BOUNDARY_CHECK_SCHEMA, record)
    path = scratch / BOUNDARY_CHECK_FILE
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    _add(
        writer,
        path,
        ROLE_BOUNDARY_CHECK,
        title="Boundary check",
        description=(
            "How the world boundary check applied to the trial, as JSON: its status and the reason."
        ),
        dest=BOUNDARY_CHECK_FILE,
    )


def _record_stop(writer: RunWriter, scratch: Path, result: RunResult) -> None:
    """Write the execution error as ``stop.json`` in the run folder.

    The record is ``{"outcome", "planned_steps", "control_calls", "end", "error"}``, built
    here from livingproof-sim's ``RunResult`` fields and checked against
    ``schemas/stop-record.schema.json``, which refuses unknown keys. Only an execution error is
    recorded. ``end`` is the verifier's boundary end when it had ended the trial, else null.
    ``run.json`` gains one artifact with role ``stop-record`` and no new field.
    """
    record = {
        "outcome": str(result.outcome),
        "planned_steps": result.planned_steps,
        "control_calls": result.control_calls,
        "end": result.end.to_record() if result.end is not None else None,
        "error": result.error,
    }
    _check(STOP_RECORD_SCHEMA, record)
    path = scratch / STOP_RECORD_FILE
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    _add(
        writer,
        path,
        ROLE_STOP_RECORD,
        title="Stop record",
        description="Why the trial stopped and the execution error, as JSON.",
        dest=STOP_RECORD_FILE,
    )


def _record_live(writer: RunWriter, scratch: Path, record: dict[str, Any]) -> None:
    """Write the live-evaluator trace and replay comparison as live.json (role live-record)."""
    _check(LIVE_RECORD_SCHEMA, record)
    path = scratch / LIVE_RECORD_FILE
    path.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    _add(
        writer,
        path,
        ROLE_LIVE_RECORD,
        title="Live evaluator record",
        description=(
            "What each live evaluator saw, reported, and settled during the trial, and its "
            "live-vs-replay comparison, as JSON."
        ),
        dest=LIVE_RECORD_FILE,
    )


def _check_evaluator_symlinks(
    eval_id: str,
    work_dir: Path,
    result_file: Path,
    result_subdir: Path,
) -> None:
    for folder in (work_dir.parent, work_dir, result_subdir):
        if folder.is_symlink():
            name = "{result_dir}" if folder == result_subdir else "the {result} folder"
            raise VerificationExecutionError(
                f"Evaluator '{eval_id}' replaced {name} with a symlink, which is not followed."
            )
    links = [p for p in (result_file, *result_subdir.rglob("*")) if p.is_symlink()]
    if links:
        names = ", ".join(
            "{result}" if p == result_file else p.relative_to(result_subdir).as_posix()
            for p in links
        )
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' left symlinks in its output, which are not followed: {names}"
        )


def _writer_supports_participation(writer: RunWriter) -> bool:
    """Whether the installed livingproof-results can record evaluator participation."""
    return "participation" in inspect.signature(writer.add_evaluator).parameters


def _declares_result_format(path: Path) -> bool:
    """Whether a JSON file is an object whose format is livingproof-evaluator-result/*."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    fmt = payload.get("format") if isinstance(payload, dict) else None
    return isinstance(fmt, str) and fmt.startswith("livingproof-evaluator-result/")


def _collect_result_sources(
    eval_id: str,
    result_file: Path,
    result_subdir: Path,
) -> list[tuple[Path, str | None]]:
    if result_file.is_file():
        return [(result_file, None)]
    candidates = [
        path for path in sorted(result_subdir.glob("*.json")) if path.name != THRESHOLDS_FILE
    ]
    # When one top-level JSON file declares an evaluator-result format, the other
    # top-level JSON files (such as health.json) are the evaluator's outputs, not
    # extra results. Without such a file every top-level JSON file stays a result.
    declared = [path for path in candidates if _declares_result_format(path)]
    chosen = declared or candidates
    sources: list[tuple[Path, str | None]] = [
        (path, f"evaluators/{eval_id}/{path.name}") for path in chosen
    ]
    if not sources:
        raise VerificationExecutionError(
            f"Evaluator '{eval_id}' exited 0 but wrote no result JSON."
        )
    return sources


@dataclass(frozen=True)
class _LoadedConfig:
    """A loaded file-based or resolved packaged verifier configuration."""

    config: dict[str, Any]
    base_dir: Path | None
    config_ref: str
    config_sha256: str
    is_packaged: bool = False


def parse_packaged_config_ref(raw: str) -> tuple[str, str] | None:
    """Parse ``packaged:<robot>/<scenario>``, or return ``None`` for a file path."""
    if not raw.startswith(PACKAGED_CONFIG_PREFIX):
        return None
    rest = raw[len(PACKAGED_CONFIG_PREFIX) :]
    robot_name, sep, scenario_id = rest.partition("/")
    if (
        not sep
        or "/" in scenario_id
        or _PROVIDER_NAME.fullmatch(robot_name) is None
        or _PROVIDER_NAME.fullmatch(scenario_id) is None
    ):
        raise VerificationExecutionError(
            f"Packaged config reference {raw!r} must look like 'packaged:<robot>/<scenario>' "
            "with lowercase names matching [a-z][a-z0-9-]* (for example "
            "'packaged:g1/walk-hallway')."
        )
    return robot_name, scenario_id


def _canonical_config_sha256(config: dict[str, Any]) -> str:
    try:
        payload = json.dumps(
            config,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise VerificationExecutionError(
            f"Cannot hash resolved packaged configuration: {exc}"
        ) from exc
    return hashlib.sha256(payload).hexdigest()


def _resolve_installed_eval_version(pkg_name: str, config_ref: str) -> str:
    try:
        dist = distribution(pkg_name)
    except PackageNotFoundError as exc:
        raise VerificationExecutionError(
            f"Packaged config {config_ref!r} references evaluator package {pkg_name!r}, "
            "which is not installed."
        ) from exc
    if not dist.version:
        raise VerificationExecutionError(
            f"Packaged config {config_ref!r} references evaluator package {pkg_name!r}, "
            "which has no installed version."
        )
    return dist.version


def _resolve_packaged_evaluator_entries(entries: list[Any], config_ref: str) -> list[Any]:
    """Fill installed versions for unversioned evaluator package entries in a packaged config."""
    resolved: list[Any] = []
    for entry in entries:
        if isinstance(entry, str) and "@" not in entry:
            if _EVALUATOR_PACKAGE_NAME.fullmatch(entry) is None:
                resolved.append(entry)
                continue
            resolved.append(
                {"package": entry, "version": _resolve_installed_eval_version(entry, config_ref)}
            )
            continue
        if (
            isinstance(entry, dict)
            and "package" in entry
            and "descriptor" not in entry
            and isinstance(entry["package"], str)
            and "@" not in entry["package"]
            and "version" not in entry
        ):
            unknown = set(entry) - {"package", "id"}
            pkg_name = entry["package"]
            if unknown or _EVALUATOR_PACKAGE_NAME.fullmatch(pkg_name) is None:
                resolved.append(entry)
                continue
            if "id" in entry and (not isinstance(entry["id"], str) or not entry["id"]):
                resolved.append(entry)
                continue
            resolved.append(
                {**entry, "version": _resolve_installed_eval_version(pkg_name, config_ref)}
            )
            continue
        resolved.append(entry)
    return resolved


def _load_packaged_scenario_config(
    robot_name: str, scenario_id: str, raw_ref: str
) -> dict[str, Any]:
    """Load a packaged scenario config lazily so legacy --no-deps images stay importable."""
    try:
        from livingproof_robot import RobotScenarioConfigError, load_scenario_config
    except ImportError as exc:
        raise VerificationExecutionError(
            f"Cannot resolve packaged config {raw_ref!r}: resolving packaged robot scenario "
            "configs requires 'livingproof-robot' 4.1.1 or later."
        ) from exc
    try:
        return load_scenario_config(robot_name, scenario_id)
    except RobotScenarioConfigError as exc:
        raise VerificationExecutionError(
            f"Cannot resolve packaged config {raw_ref!r}: {exc}"
        ) from exc


def _resolve_packaged_config(
    raw_ref: str,
    *,
    robot_override: str | None,
    sim_override: str | None,
    scenario_override: str | None,
    has_evaluator_override: bool,
) -> _LoadedConfig:
    """Resolve ``packaged:<robot>/<scenario>`` using installed entry points and versions."""
    parsed = parse_packaged_config_ref(raw_ref)
    if parsed is None:  # pragma: no cover - guarded by caller
        raise VerificationExecutionError(f"Invalid packaged config reference {raw_ref!r}.")
    cfg_robot, scenario_id = parsed

    robot_ep = _robot_entry_point(cfg_robot)
    if robot_ep is None:
        exact = [
            entry
            for entry in entry_points(group=ROBOT_ENTRY_POINT_GROUP)
            if entry.name == cfg_robot
        ]
        if len(exact) > 1:
            details = ", ".join(
                sorted(
                    f"{entry.dist.name if entry.dist is not None else 'unknown'} ({entry.value})"
                    for entry in exact
                )
            )
            raise VerificationExecutionError(
                f"Cannot resolve packaged config {raw_ref!r}: multiple distributions provide "
                f"robot {cfg_robot!r}: {details}."
            )
    scenario_ep_name = robot_ep.name if robot_ep is not None else cfg_robot
    config = _load_packaged_scenario_config(scenario_ep_name, scenario_id, raw_ref)

    if config.get("format") != CONFIG_FORMAT:
        raise VerificationExecutionError(
            f"Unsupported configuration format {config.get('format')!r}; expected {CONFIG_FORMAT!r}."
        )
    trial = config.get("trial")
    if not isinstance(trial, dict):
        raise VerificationExecutionError("Configuration requires a 'trial' object.")
    for key in ("robot", "sim", "scenario"):
        if (
            key in trial
            and trial[key] is not None
            and (not isinstance(trial[key], str) or not trial[key].strip())
        ):
            raise VerificationExecutionError(
                f"Configuration 'trial.{key}' must be a non-empty string."
            )

    if robot_ep is None:
        raise VerificationExecutionError(
            f"Cannot resolve packaged config {raw_ref!r}: robot {cfg_robot!r} has no unique "
            "installed 'livingproof.robots' entry point."
        )
    robot_dist = robot_ep.dist
    if robot_dist is None or not robot_dist.version:
        raise VerificationExecutionError(
            f"Cannot resolve robot {robot_ep.name!r}: provider {robot_ep.value!r} has no "
            "distribution metadata."
        )
    canonical_ref = f"{PACKAGED_CONFIG_PREFIX}{robot_ep.name}/{scenario_id}"
    expected_robot = f"{robot_ep.name}@{robot_dist.version}"

    if trial.get("robot") is not None:
        cfg_robot_ep_name, _ = _inspect_robot_ref(
            trial["robot"],
            source="Configuration 'trial.robot'",
            require_version=False,
        )
        if cfg_robot_ep_name != robot_ep.name:
            raise VerificationExecutionError(
                f"Packaged config {canonical_ref!r} sets trial.robot {trial['robot']!r}, "
                f"which conflicts with robot {robot_ep.name!r}."
            )
    if robot_override:
        ov_robot_ep_name, _ = _inspect_robot_ref(
            robot_override,
            source="Robot",
            require_version=False,
        )
        if ov_robot_ep_name != robot_ep.name:
            raise VerificationExecutionError(
                f"Packaged config {canonical_ref!r} names robot {robot_ep.name!r}, "
                f"which conflicts with --robot {robot_override!r}."
            )
    trial["robot"] = expected_robot

    cfg_sim_id: str | None = None
    cfg_sim_info: SimInfo | None = None
    if trial.get("sim") is not None:
        cfg_sim_info, cfg_sim_id = _inspect_sim_ref(
            trial["sim"],
            source="Configuration 'trial.sim'",
            require_version=False,
        )
    if sim_override:
        ov_sim_info, ov_sim_id = _inspect_sim_ref(
            sim_override,
            source="Simulator",
            require_version=False,
        )
        if cfg_sim_id is not None and ov_sim_id != cfg_sim_id:
            raise VerificationExecutionError(
                f"Packaged config {canonical_ref!r} sets trial.sim {trial['sim']!r}, "
                f"which conflicts with --sim {sim_override!r}."
            )
        trial["sim"] = f"{ov_sim_id}@{ov_sim_info.version}"
    elif cfg_sim_id is not None and cfg_sim_info is not None:
        trial["sim"] = f"{cfg_sim_id}@{cfg_sim_info.version}"

    if scenario_override:
        ov_base, ov_sep, ov_ver = scenario_override.partition("@")
        if ov_sep and (not ov_ver or "@" in ov_ver):
            raise VerificationExecutionError(
                f"Scenario reference {scenario_override!r} must look like <id> or <id>@<version>."
            )
        if trial.get("scenario") is not None:
            cfg_base, cfg_sep, cfg_ver = trial["scenario"].partition("@")
            if ov_base != cfg_base or (cfg_sep and ov_ver != cfg_ver):
                raise VerificationExecutionError(
                    f"Packaged config {canonical_ref!r} sets trial.scenario {trial['scenario']!r}, "
                    f"which conflicts with --scenario {scenario_override!r}."
                )
        elif ov_base != scenario_id:
            raise VerificationExecutionError(
                f"Packaged config {canonical_ref!r} names scenario {scenario_id!r}, "
                f"which conflicts with --scenario {scenario_override!r}."
            )
        trial["scenario"] = scenario_override

    if not has_evaluator_override:
        raw_evaluators = config.get("evaluators")
        if raw_evaluators is None:
            raise VerificationExecutionError(
                f"Packaged config {canonical_ref!r} omits 'evaluators'; pass one or more "
                "--evaluator descriptor paths (or set LIVINGPROOF_VERIFIER_EVALUATOR)."
            )
        if isinstance(raw_evaluators, list):
            config["evaluators"] = _resolve_packaged_evaluator_entries(
                raw_evaluators, canonical_ref
            )

    return _LoadedConfig(
        config=config,
        base_dir=None,
        config_ref=canonical_ref,
        config_sha256=_canonical_config_sha256(config),
        is_packaged=True,
    )


def run_verification(
    config_path: Path | str,
    output_dir: Path,
    evaluators: list[Path] | None = None,
    robot: str | None = None,
    sim: str | None = None,
    robot_timeout_s: float = DEFAULT_ROBOT_CALL_TIMEOUT_S,
    media: bool = True,
    scenario: str | None = None,
    commit: str | None = None,
    ci_run_url: str | None = None,
    installed_packages: Path | str | None = None,
    live_finish_timeout_s: float = DEFAULT_LIVE_FINISH_TIMEOUT_S,
) -> RunOutcome:
    """Execute the configured trial and evaluators and write one run folder.

    ``config_path`` may be a path to a JSON configuration file or a packaged robot
    scenario reference (``packaged:<robot>/<scenario>``) resolved from installed
    ``livingproof.robot_scenarios`` entry points with installed versions filled for
    ``trial.robot``, ``trial.sim``, and any unversioned evaluator package entries.

    ``commit`` and ``ci_run_url``, when set, are recorded stripped as ``provenance.commit`` and
    ``provenance.ci_run_url`` and override the config's ``provenance`` block. ``None``, an empty
    or a whitespace-only string is unset and leaves the configured value; a configured value
    that is empty or whitespace-only is unset too, so the field is null.

    ``installed_packages``, when set to a non-empty path or string, reads and validates the JSON
    output of ``livingproof install --json`` before execution and records it as
    ``provenance.installed_packages``.

    ``media`` (on by default) asks the simulator for trial media such as a screencast:
    its setup config gets ``media_dir``, the configured ``trial.media_dir`` or else a fresh
    directory, and each ``video/*`` file the simulator adds there is recorded in the run
    under ``video/`` (role ``video``). Other files are not recorded.
    With ``media=False`` there is no ``media_dir`` key and nothing is recorded.

    The run is written through ``livingproof-results`` as ``<output>/runs/<id>/run.json`` plus
    its files, and ``<output>/index.json`` is updated.

    ``evaluators``, when given, are descriptor paths that replace the config's evaluators.
    ``robot`` (or the config's ``trial.robot`` as ``<id>@<version>``), when non-empty, is
    resolved and driven before anything is written, and what ``observe()`` returns is recorded
    as one MCAP observation for the trial. An empty flag or environment variable is unset, so
    ``trial.robot`` applies; when neither sets one, no robot runs and nothing is recorded. When
    a version is given (always required in the config), it must match the installed provider's
    distribution version; a mismatch is exit 1 before anything runs. The resolved name is
    recorded as ``provenance.robot`` with the providing distribution, its version and the
    ``livingproof.robots`` entry point, read from the installed entry point without importing it.
    ``provenance.packages`` lists every installed ``livingproof*`` distribution (see
    ``livingproof_packages``).
    ``sim`` (or the config's ``trial.sim`` as ``<id>@<version>``), when non-empty, is resolved
    through livingproof-sim's ``load_sim``, with the same version check when a version is given.
    The trial is then ``setup`` (with the trial name, the world value from ``trial.world``
    and the robot's name), robot drive, ``run`` and, always, ``stop``. A ``trial.world``
    with ``document`` is read from that path and passed as ``{"spec", "sha256"}`` of the
    file, plus ``id`` and ``version`` only when the configuration names them. A
    ``trial.world`` of ``{"id", "version"}`` without ``document`` is resolved from the
    installed ``livingproof-worlds`` package and passed as
    ``{"spec", "sha256", "id", "version"}`` (an unknown id or version exits 1 before any
    simulator method runs). Its observations are recorded as
    ``observation/sim-observations.mcap`` and ``describe_sim`` fills
    ``provenance.simulator``. The configured evidence manifest is the plan input. The copy
    recorded in the run keeps that document's other fields and replaces ``plan.trials.count``,
    ``trials.count`` and ``trials.results`` with top-level ``trial``: ``name`` (the trial
    this run is driving, the same value ``run.json`` stores as ``trial.name``), ``path``
    (``trials/<name>/trial.json``, beside the manifest) and ``sha256`` of that file.
    Every simulator trial records ``trial.outcome``, how the trial executed (the run
    verdict stays the grade): PASS when it ran as planned (a completed closed loop or an
    open-loop ``run`` that returned) and ERROR for an execution error. A completed loop also records ``end`` ``time_limit`` in the trial
    file, because the trial ran for its planned ``duration_s``. Evaluators receive
    the recorded manifest. The configured file is left unchanged.
    Without ``sim`` or ``trial.sim``, no simulator runs: the configured manifest is recorded
    unchanged, and nothing else is.

    ``scenario`` (or the config's ``trial.scenario``), a reference such as
    ``walk-hallway@0.1.0``, is resolved from the installed scenario spec, the ``trial.world``
    document (from ``trial.world.document`` or installed ``livingproof-worlds``) and the
    robot and configuration profiles (either from explicit
    ``trial.robot_profile`` / ``trial.configuration_profile`` paths or from the installed robot
    package named by ``trial.robot`` and ``trial.configuration``) before any robot or simulator
    is loaded. The recorded evidence manifest then gains ``scenario``,
    ``parameters`` (the resolved inputs, limits and preconditions) and the world's id, version
    and sha256, with or without a simulator. ``trial.duration_s`` and ``trial.command`` default to
    the spec's time limit and command; the configuration's own values win. A scenario or profile
    that cannot be resolved is exit 1 and nothing is written.

    With ``trial.duration_s`` set, a simulator that has ``run_with_robot`` and a robot that
    has ``model`` and ``control``, the loop is closed: ``robot.model().to_config()`` is added
    to the setup config as ``robot_model``, and instead of ``run`` the simulator is given the
    robot and calls its ``control`` every control period for ``duration_s`` (``trial.command``
    is passed to each call). Each call's targets are recorded in the robot's observation MCAP.
    A closed loop whose call count is not the plan is an execution error. Such an execution error, and any failure of an open-loop trial once ``run``
    was called (including ``stop()``), still writes the run folder:
    verdict INCONCLUSIVE, ``trial.outcome`` ERROR, ``stop.json`` (role ``stop-record``) with
    livingproof-sim's ``execution-error`` record, no evaluators, and then VerificationExecutionError is
    raised naming that run.json (with ``outcome`` set to the recorded :class:`RunOutcome`). Otherwise the trial runs as it always has.

    ``robot_timeout_s`` is how long, in seconds, each robot call may take:
    ``capabilities``, ``observe``, and, when the loop is closed, ``model`` and
    ``control``. It must be greater than 0 and at most 600 (the trial duration
    cap). The default is 60. A call that raises ``SystemExit``, or that is still
    running when the limit is reached, fails the run. ``apply`` is not called.
    """
    timeout_s = _check_robot_call_timeout(robot_timeout_s)
    installed_package_records: list[dict[str, str]] | None = None
    if isinstance(installed_packages, Path):
        installed_package_records = load_installed_packages(installed_packages)
    elif isinstance(installed_packages, str):
        stripped_installed = installed_packages.strip()
        if stripped_installed:
            installed_package_records = load_installed_packages(Path(stripped_installed))
    elif installed_packages is not None:
        raise VerificationExecutionError(
            "Installed-packages argument must be a path, string, or None."
        )
    # Empty is unset. verify-action always exports LIVINGPROOF_VERIFIER_ROBOT and _SIM,
    # often as "", so an empty override lets trial.robot / trial.sim from the config apply.
    robot_override = robot.strip() if isinstance(robot, str) else robot
    sim_override = sim.strip() if isinstance(sim, str) else sim
    scenario_override = scenario.strip() if isinstance(scenario, str) else scenario
    if isinstance(config_path, str) and config_path.startswith(PACKAGED_CONFIG_PREFIX):
        loaded_config = _resolve_packaged_config(
            config_path,
            robot_override=robot_override or None,
            sim_override=sim_override or None,
            scenario_override=scenario_override or None,
            has_evaluator_override=bool(evaluators),
        )
    else:
        config_file = Path(config_path).resolve()
        raw_loaded = _load_json(config_file, "configuration")
        if not isinstance(raw_loaded, dict):
            raise VerificationExecutionError("Configuration must be a JSON object.")
        loaded_config = _LoadedConfig(
            config=raw_loaded,
            base_dir=config_file.parent,
            config_ref=config_file.name,
            config_sha256=_sha256_file(config_file),
        )
    config = loaded_config.config
    if config.get("format") != CONFIG_FORMAT:
        raise VerificationExecutionError(
            f"Unsupported configuration format {config.get('format')!r}; expected {CONFIG_FORMAT!r}."
        )

    trial = config.get("trial")
    if not isinstance(trial, dict):
        raise VerificationExecutionError("Configuration requires a 'trial' object.")
    configured_name = trial.get("name")
    if configured_name is not None and (
        not isinstance(configured_name, str) or not configured_name
    ):
        raise VerificationExecutionError("Configuration 'trial.name' must be a non-empty string.")
    for key in ("robot", "sim"):
        if key in trial and trial[key] is not None and not isinstance(trial[key], str):
            raise VerificationExecutionError(f"Configuration 'trial.{key}' must be a string.")

    if "evidence_manifest" in trial:
        raise RemovedConfigKeyError(
            "trial.evidence_manifest",
            "Configuration 'trial.evidence_manifest' is no longer accepted: the verifier "
            "generates the evidence manifest. Delete the key.",
        )

    end_on_settled = trial.get("end_on_settled", True)
    if not isinstance(end_on_settled, bool):
        raise VerificationExecutionError("Configuration 'trial.end_on_settled' must be a boolean.")
    if (
        isinstance(live_finish_timeout_s, bool)
        or not isinstance(live_finish_timeout_s, (int, float))
        or not math.isfinite(live_finish_timeout_s)
        or live_finish_timeout_s <= 0
    ):
        raise VerificationExecutionError("live_finish_timeout_s must be a positive finite number.")

    base_dir = loaded_config.base_dir
    try:
        catalog = load_catalog(config.get("catalog"), base_dir=base_dir)
    except CatalogError as exc:
        raise VerificationExecutionError(f"Cannot load catalog: {exc}") from exc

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

    loaded_evaluators = [_load_evaluator_entry(entry, base_dir) for entry in raw_evaluators]
    specs = [spec for spec, _ in loaded_evaluators]
    evaluator_package_versions = [pkg_version for _, pkg_version in loaded_evaluators]
    seen_eval_ids: set[str] = set()
    for spec in specs:
        eval_id = spec["id"]
        if eval_id in seen_eval_ids:
            raise VerificationExecutionError(f"Duplicate evaluator id {eval_id!r}.")
        seen_eval_ids.add(eval_id)
    duration_s, loop_command = _trial_loop(trial)
    scenario_ref = (
        trial.get("scenario")
        if loaded_config.is_packaged
        else (scenario if scenario else trial.get("scenario"))
    )
    if scenario_ref is not None and not isinstance(scenario_ref, str):
        raise VerificationExecutionError("Configuration 'trial.scenario' must be a string.")

    if loaded_config.is_packaged:
        robot_ref = trial.get("robot")
        robot_from_config = robot_ref is not None
        sim_ref = trial.get("sim")
        sim_from_config = sim_ref is not None
    else:
        robot_ref = robot_override if robot_override else trial.get("robot")
        robot_from_config = not robot_override and trial.get("robot") is not None
        sim_ref = sim_override if sim_override else trial.get("sim")
        sim_from_config = not sim_override and trial.get("sim") is not None

    robot_profile, configuration_profile = _resolve_trial_profiles(
        trial,
        base_dir,
        robot_ref=robot_ref,
        robot_from_config=robot_from_config,
        need_robot_profile=scenario_ref is not None,
    )

    trial_name = (
        configured_name
        if configured_name is not None
        else _automatic_trial_name(
            scenario_ref, trial, robot_ref, sim_ref, robot_profile, configuration_profile
        )
    )
    _check_trial_name(trial_name)
    manifest_doc = _generated_manifest(trial_name)

    resolved_scenario: ResolvedScenario | None = None
    scenario_world = _ResolvedWorld(None)
    if scenario_ref is not None:
        resolved_scenario, scenario_world = _resolve_trial_scenario(
            scenario_ref,
            trial,
            base_dir,
            robot_profile=robot_profile,
            configuration_profile=configuration_profile,
            catalog=catalog,
        )
        # The spec supplies the trial's command and time limit unless the configuration sets them.
        if trial.get("duration_s") is None and resolved_scenario.time_limit_s is not None:
            duration_s = resolved_scenario.time_limit_s
            _check_duration(duration_s, f"The time limit of scenario {scenario_ref}")
        if trial.get("command") is None:
            loop_command = resolved_scenario.command
            _check_command(loop_command, f"The command of scenario {scenario_ref}")
    robot_graders = [s["id"] for s in specs if s.get("grading") == "robot"]
    if len(robot_graders) > 1:
        raise VerificationExecutionError(
            "At most one evaluator may grade the robot; found: " + ", ".join(robot_graders)
        )

    if (
        robot_ref is not None
        and resolved_scenario is not None
        and resolved_scenario.requires_scenario_supported
    ):
        robot_load_name, robot_dist = _inspect_robot_ref(
            robot_ref,
            source="Configuration 'trial.robot'" if robot_from_config else "Robot",
            require_version=robot_from_config,
        )
        unmet_preconditions = _check_scenario_supported(robot_dist, robot_ref, resolved_scenario)
        if unmet_preconditions is not None:
            provenance_cfg = _provenance_config(config)
            inspected_sim_info: SimInfo | None = None
            inspected_sim_name: str | None = None
            if sim_ref is not None:
                inspected_sim_info, inspected_sim_name = _inspect_sim_ref(
                    sim_ref,
                    source="Configuration 'trial.sim'" if sim_from_config else "Simulator",
                    require_version=sim_from_config,
                )
            return _record_unsupported_run(
                output_dir=output_dir,
                config_ref=loaded_config.config_ref,
                config_sha256=loaded_config.config_sha256,
                provenance_cfg=provenance_cfg,
                manifest_doc=manifest_doc,
                trial_name=trial_name,
                resolved_scenario=resolved_scenario,
                scenario_world=scenario_world,
                unmet_preconditions=unmet_preconditions,
                robot_name=robot_load_name,
                sim_name=inspected_sim_name,
                sim_info=inspected_sim_info,
                commit=commit,
                ci_run_url=ci_run_url,
                installed_package_records=installed_package_records,
            )

    resolved_robot: Robot | None = None
    robot_name: str | None = None
    if robot_ref is not None:
        resolved_robot, robot_name = _resolve_robot_ref(
            robot_ref,
            source="Configuration 'trial.robot'" if robot_from_config else "Robot",
            require_version=robot_from_config,
        )
    resolved_sim: Simulator | None = None
    sim_info: SimInfo | None = None
    sim_name: str | None = None
    setup_config: dict[str, Any] = {}
    sim_world = _ResolvedWorld(None)
    if sim_ref is not None:
        resolved_sim, sim_info, sim_name = _resolve_sim_ref(
            sim_ref,
            source="Configuration 'trial.sim'" if sim_from_config else "Simulator",
            require_version=sim_from_config,
        )
        sim_world = (
            scenario_world
            if resolved_scenario is not None
            else _resolve_trial_world(trial, _sim_context(sim_name), base_dir, catalog)
        )
        setup_config = {
            "trial": trial_name,
            "world": sim_world.value,
            "robot": robot_name,
        }
        if resolved_scenario is not None and resolved_scenario.start is not None:
            # The simulator starts the robot where the scenario says it starts, not at the origin.
            setup_config["start"] = resolved_scenario.start
    # The world document this trial read, if any: the scenario's, or the simulator's.
    resolved_run_world = sim_world if sim_name is not None else scenario_world
    run_world = resolved_run_world.value
    world_source = resolved_run_world.source_path
    world_bytes = resolved_run_world.raw_bytes
    world_sha256: str | None = (
        run_world["sha256"] if isinstance(run_world, dict) and "spec" in run_world else None
    )
    media_root, media_before, media_scratch = _media_request(
        media and sim_name is not None, optional_paths["media_dir"]
    )
    if media_root is not None:
        setup_config["media_dir"] = str(media_root)
    loop = _plan_closed_loop(
        duration_s, loop_command, resolved_sim, resolved_robot, robot_name, timeout_s
    )
    if loop is not None:
        setup_config = {**setup_config, "robot_model": loop.robot_model}
    boundary_plan = (
        plan_boundary(
            setup_config.get("world"),
            closed_loop=loop is not None,
            exit=resolved_scenario.exit if resolved_scenario is not None else None,
        )
        if sim_name is not None
        else None
    )
    if loop is not None:
        loop.recorder.boundary = boundary_plan
        loop.recorder.control_dt_s = loop.control_dt_s

    output_root = output_dir.resolve()

    run_id = uuid7()
    started_at = _utc_now()
    evaluator_records: list[dict[str, Any]] = []
    verdicts: list[str] = []

    with tempfile.TemporaryDirectory(prefix="livingproof-verifier-") as scratch_name:
        scratch = Path(scratch_name)
        live_session: LiveSession | None = None
        live_finished: dict[str, LiveFinishedEvaluator] = {}
        live_entries: list[dict[str, Any]] = []
        if loop is not None:
            # Live evaluators start before the run folder is written, so the scenario and world
            # copies are written now, to the same bytes the run records later, and named in begin
            # (livingproof-evaluator-scenario#276).
            recorded_inputs = _stage_recorded_inputs(
                scratch,
                resolved_scenario,
                world_source,
                world_sha256,
                world_bytes,
            )
            begin_payload = {
                "trial": {
                    "name": trial_name,
                    "duration_s": duration_s,
                    "control_dt_s": loop.control_dt_s,
                    "planned_steps": loop.steps,
                },
                "scenario": resolved_scenario.record() if resolved_scenario is not None else None,
                "world": _world_name(
                    resolved_scenario,
                    run_world.get("spec") if isinstance(run_world, dict) else None,
                ),
                "thresholds": optional_paths["thresholds"],
                "robot": robot_name,
                "simulator": sim_name,
                "recorded_inputs": recorded_inputs,
            }
            live_session = start_live_session(
                specs=specs,
                scratch=scratch,
                expand_arguments=_expand_arguments,
                optional_paths=optional_paths,
                begin_payload=begin_payload,
                end_on_settled=end_on_settled,
                error_cls=VerificationExecutionError,
            )
            if live_session is not None:
                loop.recorder.live_session = live_session

        state = _TrialState()
        # Advisory host vitals: sampled while the trial runs, never affecting it.
        host_health = _start_host_health(output_root)
        try:
            observation, sim_observations = _run_trial(
                resolved_sim,
                sim_name,
                setup_config,
                resolved_robot,
                robot_name,
                loop,
                timeout_s,
                state,
            )
            trial_error = state.error
            if live_session is not None:
                if trial_error is not None:
                    live_session.abort_all()
                    live_session = None
                else:
                    if (
                        sim_observations is not None
                        and len(sim_observations) > live_session.delivered_ticks
                    ):
                        for obs in sim_observations[live_session.delivered_ticks :]:
                            live_session.enqueue_step(
                                live_session.delivered_ticks + 1,
                                float(obs.time_s),
                                _json_form(obs.values),
                            )
                    live_finished = live_session.finish_all(
                        trial_end=_trial_end(loop, trial_error) or CLOSED_LOOP_END,
                        timeout_s=live_finish_timeout_s,
                    )
        except BaseException:
            _stop_host_health(host_health)
            if live_session is not None:
                live_session.abort_all()
            raise
        _stop_host_health(host_health)

        robot_observations = [observation] if observation is not None else []
        if loop is not None:
            robot_observations += loop.robot_observations()

        writer = RunWriter(scratch / "run", run_id=run_id)
        # The manifest is generated from the config. With a simulator its recorded copy
        # also names the trial this run drove.
        generated = _manifest_with_scenario(manifest_doc, resolved_scenario)
        host_health_src = _prepare_host_health(
            host_health, scratch, sim_observations, robot_observations
        )
        if host_health_src is not None:
            # Listed so evaluators given the evidence manifest can find the file.
            generated = {**generated, "host_health": {"path": HOST_HEALTH_PATH}}
        if sim_observations is None:
            artifact = _record_manifest(writer, scratch, generated)
            evidence_manifest = writer.folder / artifact.path
        else:
            evidence_manifest = _record_driven_trial(
                writer,
                scratch,
                generated,
                trial_name,
                sim_observations,
                end=_trial_end(loop, trial_error),
                outcome=state.outcome(loop),
            )
        named_inputs = _record_scenario_inputs(
            writer,
            scratch,
            resolved_scenario,
            world_source,
            world_sha256,
            run_world.get("spec") if isinstance(run_world, dict) else None,
            world_bytes=world_bytes,
        )
        if resolved_scenario is None and sim_name is not None and loop is not None:
            _record_direct_command_context(
                writer,
                scratch,
                trial_name=trial_name,
                command=loop_command,
                duration_s=duration_s,
                world_name=named_inputs.get("world"),
                robot_name=robot_name,
                sim_name=sim_name,
                closed_loop_steps=loop.steps,
                control_dt_s=loop.control_dt_s,
            )
        if robot_observations:
            mcap_path = scratch / "observations" / trial_name / "observations.mcap"
            try:
                recorded = _write_observation_mcap(robot_observations, mcap_path)
            except (OSError, ValueError, TypeError) as exc:
                raise VerificationExecutionError(
                    f"Cannot record robot {robot_name!r} observation for trial {trial_name!r}: "
                    f"{exc}"
                ) from exc
            _add(
                writer,
                recorded,
                ROLE_OBSERVATION,
                title="Robot observations",
                description=(
                    "Robot observations recorded during the trial, as an MCAP file readable with "
                    "the mcap Python package."
                ),
            )
        if sim_observations is not None:
            sim_path = scratch / "sim-observations" / trial_name / SIM_OBSERVATION_FILE
            try:
                sim_recorded = _write_observation_mcap(
                    sim_observations, sim_path, topic=SIM_TOPIC, schema_name=SIM_SCHEMA
                )
            except (OSError, ValueError, TypeError) as exc:
                raise VerificationExecutionError(
                    f"Cannot record simulator {sim_name!r} observations for trial "
                    f"{trial_name!r}: {exc}"
                ) from exc
            _add(
                writer,
                sim_recorded,
                ROLE_OBSERVATION,
                title="Simulator observations",
                description=(
                    "Simulator observations recorded during the trial, one message each, as an "
                    "MCAP file readable with the mcap Python package."
                ),
                dest=f"observation/{SIM_OBSERVATION_FILE}",
            )
        if host_health_src is not None:
            _record_host_health(writer, host_health_src)
        if media_root is not None:
            _record_media(writer, media_root, media_before, trial_name)
        if media_scratch is not None:
            media_scratch.cleanup()

        if boundary_plan is not None:
            _record_boundary_check(writer, scratch, boundary_plan)
        if trial_error is not None:
            # The trial is recorded as ERROR with the error in stop.json. Nothing is graded.
            _record_stop(writer, scratch, state.error_result(loop))
            specs = []

        for position, spec in enumerate(specs):
            eval_id = spec["id"]
            module = spec["entrypoint"]["module"]
            work_dir = scratch / "evaluators" / str(position)
            result_file = work_dir / "result.json"
            result_subdir = work_dir / "out"
            result_subdir.mkdir(parents=True)

            variables: dict[str, str | None] = {
                "evidence_manifest": str(evidence_manifest),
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
            # output, so the run is refused before anything is copied into it.
            _check_evaluator_symlinks(eval_id, work_dir, result_file, result_subdir)
            result_sources = _collect_result_sources(eval_id, result_file, result_subdir)

            eval_verdicts: list[str] = []
            stated_verdict = False
            eval_version = "unknown"
            eval_format = spec.get("result", "unknown")
            eval_title: str | None = None
            replay_settled_tick: int | None = None
            for path, result_dest in result_sources:
                payload = _load_json(path, f"evaluator '{eval_id}' result")
                if not isinstance(payload, dict):
                    raise VerificationExecutionError(
                        f"Evaluator '{eval_id}' result at {path} must be a JSON object."
                    )
                eval_verdicts.append(_extract_verdict(payload))
                stated_verdict = stated_verdict or _states_verdict(payload)
                if replay_settled_tick is None:
                    replay_settled_tick = extract_settled_tick(payload)
                if eval_version == "unknown":
                    eval_version = _extract_evaluator_version(payload)
                if isinstance(payload.get("format"), str):
                    eval_format = payload["format"]
                if eval_title is None:
                    eval_title = _extract_evaluator_title(payload)
                _add(
                    writer,
                    path,
                    ROLE_EVALUATOR_RESULT,
                    title="Evaluator result",
                    description=(
                        f"The result of evaluator {eval_id!r}, as JSON: its verdict and the checks "
                        "behind it."
                    ),
                    producer=eval_id,
                    dest=result_dest,
                )

            if eval_version == "unknown" and evaluator_package_versions[position] is not None:
                eval_version = evaluator_package_versions[position]

            recorded = {path for path, _ in result_sources}
            for extra in sorted(p for p in result_subdir.rglob("*") if p.is_file()):
                if extra in recorded:
                    continue
                relative = extra.relative_to(result_subdir).as_posix()
                if relative == THRESHOLDS_FILE:
                    _add(
                        writer,
                        extra,
                        ROLE_THRESHOLDS,
                        title="Thresholds",
                        description=f"The limits evaluator {eval_id!r} graded the trial against, as JSON.",
                        producer=eval_id,
                    )
                else:
                    out_title, out_desc = _evaluator_output_metadata(extra, eval_id, relative)
                    _add(
                        writer,
                        extra,
                        ROLE_EVALUATOR_OUTPUT,
                        title=out_title,
                        description=out_desc,
                        producer=eval_id,
                        dest=f"evaluators/{eval_id}/output/{relative}",
                    )

            combined_eval_verdict = _aggregate_verdict(eval_verdicts)

            if eval_id in live_finished:
                live_eval = live_finished[eval_id]
                _check_evaluator_symlinks(
                    eval_id,
                    live_eval.work_dir,
                    live_eval.result_file,
                    live_eval.result_subdir,
                )
                live_sources = _collect_result_sources(
                    eval_id, live_eval.result_file, live_eval.result_subdir
                )
                live_verdicts: list[str] = []
                for live_path, _ in live_sources:
                    live_payload = _load_json(live_path, f"live evaluator '{eval_id}' result")
                    if not isinstance(live_payload, dict):
                        raise VerificationExecutionError(
                            f"Live evaluator '{eval_id}' result at {live_path} must be a "
                            "JSON object."
                        )
                    live_verdicts.append(_extract_verdict(live_payload))
                live_verdict = _aggregate_verdict(live_verdicts)
                live_result_path = live_sources[0][0]
                replay_result_path = result_sources[0][0]
                comparison = compare_live_and_replay(
                    live=live_eval,
                    live_verdict=live_verdict,
                    live_result_sha256=_sha256_file(live_result_path),
                    replay_verdict=combined_eval_verdict,
                    replay_result_sha256=_sha256_file(replay_result_path),
                    replay_settled_tick=replay_settled_tick,
                )
                live_entries.append(comparison.record_entry)
                if not comparison.agreement:
                    # Keep the live raw output alongside replay's output; neither provisional
                    # verdict enters the grade fold (Keel's fold rule).
                    _add(
                        writer,
                        live_result_path,
                        ROLE_EVALUATOR_OUTPUT,
                        title="Live evaluator result",
                        description=(
                            f"The live result of evaluator {eval_id!r} kept alongside replay "
                            "after live-vs-replay disagreement, as JSON."
                        ),
                        producer=eval_id,
                        dest=f"evaluators/{eval_id}/live-result.json",
                    )
                combined_eval_verdict = comparison.verdict_for_fold

            # A grading: none evaluator whose result states no verdict is advisory: it is
            # recorded with participation "advisory" and no verdict, and never folded
            # into the overall run verdict.
            advisory = spec.get("grading", "none") == "none" and not stated_verdict
            record: dict[str, Any] = {
                "id": eval_id,
                "title": eval_title or eval_id,
                "version": eval_version,
                "grading": spec.get("grading", "none"),
                "result_format": eval_format,
            }
            if advisory:
                record["participation"] = "advisory"
            else:
                verdicts.append(combined_eval_verdict)
                record["verdict"] = combined_eval_verdict
            evaluator_records.append(record)

        if live_session is not None and live_entries:
            _record_live(writer, scratch, build_live_record(live_session, live_entries))

        completed_at = _utc_now()
        if trial_error is not None:
            overall_verdict = "INCONCLUSIVE"
        elif boundary_plan is not None and boundary_plan.status == UNDECLARED:
            # The world declares no boundaries the trial could be locked to: never PASS.
            overall_verdict = _aggregate_verdict([*verdicts, "INCONCLUSIVE"])
        else:
            overall_verdict = _aggregate_verdict(verdicts)

        provenance_cfg = _provenance_config(config)

        for record in evaluator_records:
            # ``participation`` is passed only for advisory entries, and ``verdict`` is
            # omitted for them, so graded entries are written exactly as before.
            extra: dict[str, Any] = {}
            if "participation" not in record:
                extra["verdict"] = record["verdict"]
            elif _writer_supports_participation(writer):
                extra["participation"] = record["participation"]
            else:
                # livingproof-results before 4.8.0 (still bundled in older livingproof
                # images) has no participation field and requires a verdict. Record
                # NONE, which is not INCONCLUSIVE, and still keep it out of the fold.
                extra["verdict"] = "NONE"
            writer.add_evaluator(
                record["id"],
                title=record["title"],
                version=record["version"],
                grading=record["grading"],
                result_format=record["result_format"],
                **extra,
            )
        provenance = _build_provenance(
            config_ref=loaded_config.config_ref,
            config_sha256=loaded_config.config_sha256,
            provenance_cfg=provenance_cfg,
            commit=commit,
            ci_run_url=ci_run_url,
            completed_at=completed_at,
            robot_name=robot_name,
            sim_name=sim_name,
            sim_info=sim_info,
            installed_package_records=installed_package_records,
        )
        try:
            writer.finish(
                trial=trial_name,
                verdict=overall_verdict,
                started_at=started_at,
                provenance=provenance,
                scenario=named_inputs.get("scenario"),
                world=named_inputs.get("world"),
            )
            stored = save_run(output_root, scratch / "run")
        except (OSError, ValueError) as exc:
            raise VerificationExecutionError(f"Cannot write the run result: {exc}") from exc

    result_path = stored / "run.json"
    run_result = json.loads(result_path.read_text(encoding="utf-8"))
    outcome = RunOutcome(
        run_id=run_id, verdict=overall_verdict, result_path=result_path, result=run_result
    )
    if trial_error is not None:
        # The run still could not execute: exit 1, with the recorded ERROR trial named.
        raise VerificationExecutionError(
            f"{str(trial_error).rstrip('.')}. The trial is recorded as ERROR in {result_path}.",
            outcome=outcome,
        ) from trial_error
    return outcome


_MAX_SVG_META_BYTES = 2 * 1024 * 1024
_SVG_NS = "http://www.w3.org/2000/svg"
_XML_DTD_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _svg_child_text(root: ET.Element, name: str) -> str | None:
    tags = (name, f"{{{_SVG_NS}}}{name}")
    for child in root:
        if child.tag in tags:
            text = " ".join("".join(child.itertext()).split())
            if text:
                return text
    return None


def _evaluator_output_metadata(path: Path, eval_id: str, relative: str) -> tuple[str, str]:
    default_title = "Evaluator output"
    default_desc = f"A file evaluator {eval_id!r} wrote while grading: {relative}."
    if path.suffix.lower() != ".svg":
        return default_title, default_desc
    try:
        if path.stat().st_size > _MAX_SVG_META_BYTES:
            return default_title, default_desc
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return default_title, default_desc
    if _XML_DTD_RE.search(text):
        return default_title, default_desc
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return default_title, default_desc
    if root.tag not in ("svg", f"{{{_SVG_NS}}}svg"):
        return default_title, default_desc
    title = _svg_child_text(root, "title") or default_title
    desc = _svg_child_text(root, "desc") or default_desc
    return title, desc
