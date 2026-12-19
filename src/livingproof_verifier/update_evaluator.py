# SPDX-License-Identifier: Apache-2.0
"""Append recorded evaluator results to a new, verified Results snapshot."""

from __future__ import annotations

import json
import re
import shutil
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from livingproof_results import Run, RunVerificationError, RunWriter, verify_run
from livingproof_results.run import (
    ROLE_EVALUATOR_OUTPUT,
    ROLE_EVALUATOR_RESULT,
    ROLE_REVIEW_INSTRUCTIONS,
    resolve_in_folder,
    write_json_atomic,
)

_EVALUATOR_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_FIELDS = {
    "id",
    "title",
    "version",
    "verdict",
    "description",
    "grading",
    "participation",
    "result_format",
    "reasons",
}


def _bundle_file(root: Path, name: str) -> Path:
    if not isinstance(name, str) or any(part in {"", ".", ".."} for part in name.split("/")):
        raise ValueError("Bundle paths must be canonical relative file paths.")
    if "\\" in name:
        raise ValueError("Bundle paths must use forward slashes.")
    return resolve_in_folder(root, name)


def _index_entry(
    writer: RunWriter, manifest: dict[str, Any], root: Path, entry: dict[str, Any]
) -> None:
    if not isinstance(entry, dict) or set(entry) != {"evaluator", "files"}:
        raise ValueError("Each bundle entry must declare an evaluator and its files.")
    evaluator, files = entry["evaluator"], entry["files"]
    if not isinstance(evaluator, dict) or not {"id", "title", "version"} <= set(evaluator):
        raise ValueError("A recorded evaluator requires id, title and version.")
    if set(evaluator) - _FIELDS:
        raise ValueError("Unknown recorded evaluator metadata.")
    evaluator_id = evaluator["id"]
    if not isinstance(evaluator_id, str) or not _EVALUATOR_ID.fullmatch(evaluator_id):
        raise ValueError("Evaluator ID must be a single path component.")
    if any(saved["id"] == evaluator_id for saved in manifest["evaluators"]):
        raise ValueError(f"Evaluator {evaluator_id!r} is already recorded.")
    if not isinstance(files, list) or not files:
        raise ValueError("Evaluator files must be a nonempty list.")
    if "reasons" in evaluator and (
        not isinstance(evaluator["reasons"], list)
        or any(not isinstance(reason, str) for reason in evaluator["reasons"])
    ):
        raise ValueError("Evaluator reasons must be a list of strings.")
    prefix = f"evaluators/{evaluator_id}/"
    recorded = {a["path"] for a in manifest["artifacts"]}
    results = 0
    for file in files:
        if not isinstance(file, dict) or set(file) != {"path", "role", "title", "description"}:
            raise ValueError("Each file must declare a path, role, title and description.")
        name, role = file["path"], file["role"]
        source = _bundle_file(root, name)
        if role == ROLE_EVALUATOR_RESULT and name == prefix + "result.json":
            results += 1
        elif role == ROLE_REVIEW_INSTRUCTIONS and name.startswith(
            (prefix + "output/", prefix + "review-instructions/")
        ):
            pass
        elif role != ROLE_EVALUATOR_OUTPUT or not name.startswith(prefix + "output/"):
            raise ValueError(
                "Evaluator files must declare evaluator-result at result.json, "
                "evaluator-output under output/, or review-instructions under "
                "output/ or review-instructions/."
            )
        if name in recorded:
            raise ValueError(f"File {name!r} is already recorded.")
        artifact = writer.add_file(
            source,
            role,
            title=file["title"],
            description=file["description"],
            producer=evaluator_id,
            dest=name,
        )
        manifest["artifacts"].append(artifact.to_dict())
        recorded.add(name)
    if results != 1:
        raise ValueError(f"Evaluator {evaluator_id!r} must declare one result.json.")
    metadata = {key: value for key, value in evaluator.items() if key != "id"}
    manifest["evaluators"].append(writer.add_evaluator(evaluator_id, **metadata))


_GRADE_ORDER = ("FAIL", "INCONCLUSIVE", "PASS")


def _overall_grade(manifest: dict[str, Any]) -> str:
    """Lowest of the automated verdict and every entry with participation 'grading'."""
    verdicts = [manifest["automated_verdict"]]
    for entry in manifest["evaluators"]:
        if entry.get("participation") == "grading":
            verdicts.append(entry.get("verdict"))
    unknown = [v for v in verdicts if v not in _GRADE_ORDER]
    if unknown:
        raise ValueError(f"Cannot grade a revision with verdict {unknown[0]!r}.")
    return min(verdicts, key=_GRADE_ORDER.index)


def update_evaluators(previous: Path, bundle: Path, output: Path) -> Run:
    """Index a local bundle into a new revision without changing any verdicts.

    ``bundle`` is a JSON index next to its declared files. The caller is responsible
    for selecting the predecessor, authenticating reviews and publishing the output.
    Neither the predecessor nor the bundle is modified.
    """
    return _successor(previous, bundle, output, grade=False)


def grade_revision(previous: Path, bundle: Path, output: Path) -> Run:
    """Index a local bundle into a new revision and grade it from approved reviews.

    The successor keeps the run ID, increments revision, records the original
    automated verdict as automated_verdict (carried forward from the predecessor
    when it already has one) and the SHA-256 of the predecessor run.json bytes as
    predecessor_sha256. Its verdict is the lowest of automated_verdict and
    the verdict of every evaluator entry whose participation is grading
    (FAIL < INCONCLUSIVE < PASS). Advisory, instructional and legacy
    entries without participation do not change the grade.

    The caller selects the predecessor, decides which reviews are approved and
    publishes the output. Neither the predecessor nor the bundle is modified.
    """
    return _successor(previous, bundle, output, grade=True)


def _successor(previous: Path, bundle: Path, output: Path, *, grade: bool) -> Run:
    previous, bundle, output = Path(previous), Path(bundle), Path(output)
    if (
        output.exists()
        or output.is_symlink()
        or output.resolve().is_relative_to(previous.resolve())
    ):
        raise ValueError("Choose a new output folder outside the previous snapshot.")
    if previous.is_symlink() or bundle.is_symlink():
        raise ValueError("Pass the saved run and bundle directly, not symlinks.")
    source = verify_run(previous)
    entries = json.loads(bundle.read_bytes())
    if not isinstance(entries, list) or not entries:
        raise ValueError("An evaluator bundle must be a nonempty list of additions.")

    # Start with the verified manifest rather than reconstructing old rows, which
    # would lose recorded metadata. Use the normal writer for every new row.
    manifest = json.loads(json.dumps(source.manifest))
    manifest["revision"] = manifest.get("revision", 1) + 1
    if grade:
        manifest["automated_verdict"] = source.manifest.get(
            "automated_verdict", source.manifest["verdict"]
        )
        manifest["predecessor_sha256"] = sha256((previous / "run.json").read_bytes()).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as work:
        stage = Path(work) / "run"
        writer = RunWriter(stage, run_id=source.id)
        for artifact in source.artifacts:
            target = resolve_in_folder(stage, artifact.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source.path(artifact), target)
        bundle_root = bundle.parent.absolute()
        for entry in entries:
            _index_entry(writer, manifest, bundle_root, entry)
        if grade:
            manifest["verdict"] = _overall_grade(manifest)
        write_json_atomic(stage / "run.json", manifest)
        try:
            verify_run(stage)
        except RunVerificationError as exc:
            raise ValueError(str(exc)) from exc
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        stage.rename(output)
    return Run(output, manifest)
