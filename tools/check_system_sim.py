# SPDX-License-Identifier: Apache-2.0
"""Require that every system-test run used the mock simulator (#33).

``check_system_sim.py RESULTS_DIR... [--simulator mock] [--world-id ID]
[--image-version VERSION] [--expect-end WORD] [--expect-boundary-check STATUS]
[--artifact-prefix PREFIX --case NAME=VERDICT...] [--summary FILE]`` finds each
``run.json`` under the downloaded system-test results and exits 1, naming what is
missing, unless each run shows the simulator was involved:

- ``provenance.simulator.name`` is the expected simulator, with a non-empty ``version``
  and ``entry_point``;
- an ``observation`` artifact sits at ``trials/<trial>/observation/sim-observations.mcap``,
  on disk, with the listed sha256;
- that MCAP holds ``/sim/observation`` messages, and, with ``--world-id``, the first one
  carries that world id (the mock simulator echoes the world it was set up with);
- with ``--image-version``, ``provenance.image`` records that image version, and any
  recorded ``ref`` is digest-pinned with its ``sha256:...`` part as ``digest`` (verifier#64);
- with ``--expect-end``, the trial file is the closed-loop record ``{"end", "observations"}``
  (an open-loop trial file is a bare list) and its ``end`` is that word, so a closed-loop
  trial ran and ended as expected (verifier#73);
- with ``--expect-boundary-check``, the run lists ``boundary-check.json`` (role ``x-boundary-check``)
  with its sha256 and its ``status`` is that word (``checked`` for a world that declares its
  boundaries), so the boundary check was applied and not skipped (verifier#73).

With ``--case``, each case's results must be in exactly one downloaded artifact folder
``<PREFIX>-<NAME>-<run_id>-<attempt>`` holding exactly one ``run.json`` whose verdict is
``VERDICT``. A missing, extra or unknown case, or a verdict from the wrong case, fails.

On success it prints, and appends to ``--summary``, one Markdown line per run with the
simulator name, version and entry point, the sim artifact path and sha256, the
message count and, with ``--image-version``, the recorded image version and ref.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

TRIAL_FILE = "trial.json"
BOUNDARY_ROLE = "x-boundary-check"
SIM_FILE = "sim-observations.mcap"
SIM_TOPIC = "/sim/observation"
IMAGE_REF = re.compile(r"[^@\s]+@(?P<digest>sha256:[0-9a-f]{64})")


class SimEvidenceError(Exception):
    """A system-test run does not show the expected simulator."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sim_messages(path: Path) -> list[dict[str, Any]]:
    from mcap.reader import make_reader

    with path.open("rb") as handle:
        return [
            json.loads(message.data)
            for _schema, channel, message in make_reader(handle).iter_messages()
            if channel.topic == SIM_TOPIC
        ]


def check_image(run_json: Path, provenance: Any, image_version: str) -> dict[str, Any]:
    """Return ``provenance.image`` if it records ``image_version``, or raise ``SimEvidenceError``.

    A recorded ``ref`` must be digest-pinned and its ``sha256:...`` part must be the recorded
    ``digest``. The shared system test runs a candidate in an image it builds in the job,
    which has no digest, so there the image records its version and no reference.
    """
    image = provenance.get("image") if isinstance(provenance, dict) else None
    if not isinstance(image, dict):
        raise SimEvidenceError(f"{run_json}: no provenance.image, so the image is not recorded")
    if image.get("version") != image_version:
        raise SimEvidenceError(
            f"{run_json}: provenance.image.version is {image.get('version')!r}, "
            f"expected {image_version!r}"
        )
    ref = image.get("ref")
    if ref is not None:
        match = IMAGE_REF.fullmatch(ref) if isinstance(ref, str) else None
        if match is None or image.get("digest") != match.group("digest"):
            raise SimEvidenceError(
                f"{run_json}: provenance.image.ref {ref!r} and digest "
                f"{image.get('digest')!r} do not agree"
            )
    elif "digest" in image:
        raise SimEvidenceError(f"{run_json}: provenance.image has a digest but no ref")
    return {"version": image["version"], "ref": ref, "digest": image.get("digest")}


def check_end(run_json: Path, run: dict[str, Any], trial_name: Any, expected: str) -> str:
    """Return the trial file's ``end`` if it is ``expected``, or raise ``SimEvidenceError``."""
    path = f"trials/{trial_name}/evidence-manifest/trials/{trial_name}/{TRIAL_FILE}"
    artifacts = run.get("artifacts") if isinstance(run.get("artifacts"), list) else []
    listed = [item for item in artifacts if isinstance(item, dict) and item.get("path") == path]
    if len(listed) != 1:
        raise SimEvidenceError(f"{run_json}: expected one trial file artifact at {path}")
    file = run_json.parent / path
    if not file.is_file():
        raise SimEvidenceError(f"{run_json}: {path} is listed but not on disk")
    if listed[0].get("sha256") != _sha256(file):
        raise SimEvidenceError(f"{run_json}: {path} does not match its listed sha256")
    try:
        record = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SimEvidenceError(f"{run_json}: {path} is not JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise SimEvidenceError(f"{run_json}: {path} is not a closed-loop trial record")
    if record.get("end") != expected:
        raise SimEvidenceError(
            f"{run_json}: the trial ended {record.get('end')!r}, expected {expected!r}"
        )
    return expected


def check_boundary(run_json: Path, run: dict[str, Any], expected: str) -> str:
    """Return the boundary check's ``status`` if it is ``expected``, or raise ``SimEvidenceError``."""
    artifacts = run.get("artifacts") if isinstance(run.get("artifacts"), list) else []
    listed = [a for a in artifacts if isinstance(a, dict) and a.get("role") == BOUNDARY_ROLE]
    if len(listed) != 1 or not isinstance(listed[0].get("path"), str):
        raise SimEvidenceError(f"{run_json}: expected one {BOUNDARY_ROLE} artifact")
    file = run_json.parent / listed[0]["path"]
    if not file.is_file():
        raise SimEvidenceError(f"{run_json}: {listed[0]['path']} is listed but not on disk")
    if listed[0].get("sha256") != _sha256(file):
        raise SimEvidenceError(f"{run_json}: {listed[0]['path']} does not match its listed sha256")
    try:
        record = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SimEvidenceError(f"{run_json}: {listed[0]['path']} is not JSON: {exc}") from exc
    status = record.get("status") if isinstance(record, dict) else None
    if status != expected:
        raise SimEvidenceError(
            f"{run_json}: the boundary check is {status!r}, expected {expected!r}"
        )
    return expected


def check_run(
    run_json: Path,
    *,
    simulator: str = "mock",
    world_id: str | None = None,
    image_version: str | None = None,
    expect_end: str | None = None,
    expect_boundary_check: str | None = None,
) -> dict[str, Any]:
    """Return what the run recorded about its simulator, or raise ``SimEvidenceError``."""
    try:
        run = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SimEvidenceError(f"{run_json}: cannot read run.json: {exc}") from exc
    if not isinstance(run, dict):
        raise SimEvidenceError(f"{run_json}: run.json is not an object")

    provenance = run.get("provenance")
    recorded = provenance.get("simulator") if isinstance(provenance, dict) else None
    if not isinstance(recorded, dict):
        raise SimEvidenceError(f"{run_json}: no provenance.simulator, so no simulator ran")
    if recorded.get("name") != simulator:
        raise SimEvidenceError(
            f"{run_json}: provenance.simulator.name is {recorded.get('name')!r}, "
            f"expected {simulator!r}"
        )
    for key in ("version", "entry_point"):
        if not isinstance(recorded.get(key), str) or not recorded[key]:
            raise SimEvidenceError(f"{run_json}: provenance.simulator.{key} is missing or empty")

    trial = run.get("trial")
    trial_name = trial.get("name") if isinstance(trial, dict) else None
    expected_path = f"trials/{trial_name}/observation/{SIM_FILE}"
    artifacts = run.get("artifacts") if isinstance(run.get("artifacts"), list) else []
    listed = [
        item
        for item in artifacts
        if isinstance(item, dict)
        and item.get("role") == "observation"
        and item.get("path") == expected_path
    ]
    if not listed:
        raise SimEvidenceError(f"{run_json}: no observation artifact at {expected_path}")
    (artifact,) = listed
    mcap_path = run_json.parent / expected_path
    if not mcap_path.is_file():
        raise SimEvidenceError(f"{run_json}: {expected_path} is listed but not on disk")
    sha256 = _sha256(mcap_path)
    if artifact.get("sha256") != sha256:
        raise SimEvidenceError(f"{run_json}: {expected_path} does not match its listed sha256")

    try:
        messages = _sim_messages(mcap_path)
    except Exception as exc:
        raise SimEvidenceError(f"{run_json}: cannot read {expected_path}: {exc}") from exc
    if not messages:
        raise SimEvidenceError(f"{run_json}: {expected_path} has no {SIM_TOPIC} messages")
    if world_id is not None:
        values = messages[0].get("values") if isinstance(messages[0], dict) else None
        world = values.get("world") if isinstance(values, dict) else None
        seen = world.get("id") if isinstance(world, dict) else None
        if seen != world_id:
            raise SimEvidenceError(
                f"{run_json}: the first {SIM_TOPIC} message has world id {seen!r}, "
                f"expected {world_id!r}"
            )

    image = check_image(run_json, provenance, image_version) if image_version is not None else None
    end = check_end(run_json, run, trial_name, expect_end) if expect_end is not None else None

    boundary = (
        check_boundary(run_json, run, expect_boundary_check)
        if expect_boundary_check is not None
        else None
    )

    return {
        "run": run_json,
        "image": image,
        "end": end,
        "boundary_check": boundary,
        "name": recorded["name"],
        "distribution": recorded.get("distribution"),
        "version": recorded["version"],
        "entry_point": recorded["entry_point"],
        "path": expected_path,
        "sha256": sha256,
        "messages": len(messages),
    }


def check_results(
    roots: list[Path],
    *,
    simulator: str = "mock",
    world_id: str | None = None,
    image_version: str | None = None,
    expect_end: str | None = None,
    expect_boundary_check: str | None = None,
) -> list[dict[str, Any]]:
    """Check every ``run.json`` under ``roots``; there must be at least one."""
    runs = sorted(path for root in roots for path in Path(root).rglob("run.json"))
    if not runs:
        raise SimEvidenceError("no run.json found in the system-test results")
    return [
        check_run(
            path,
            simulator=simulator,
            world_id=world_id,
            image_version=image_version,
            expect_end=expect_end,
            expect_boundary_check=expect_boundary_check,
        )
        for path in runs
    ]


def check_cases(
    roots: list[Path],
    *,
    prefix: str,
    cases: dict[str, str],
    simulator: str = "mock",
    world_id: str | None = None,
    image_version: str | None = None,
    expect_end: str | None = None,
    expect_boundary_check: str | None = None,
) -> list[dict[str, Any]]:
    """Map each case's artifact folder to one ``run.json`` with that case's verdict."""
    folder = re.compile(rf"{re.escape(prefix)}-(?P<case>[A-Za-z0-9_]+)-\d+-\d+")
    found: dict[str, list[Path]] = {}
    for root in roots:
        for child in sorted(Path(root).iterdir()) if Path(root).is_dir() else []:
            match = folder.fullmatch(child.name)
            if not child.is_dir() or not match:
                continue
            case = match.group("case")
            if case not in cases:
                raise SimEvidenceError(f"unexpected system-test case {case!r} ({child.name})")
            found.setdefault(case, []).append(child)
    results = []
    for case, verdict in cases.items():
        folders = found.get(case, [])
        if len(folders) != 1:
            raise SimEvidenceError(
                f"case {case!r}: expected one {prefix}-{case}-* results folder, found {len(folders)}"
            )
        runs = sorted(folders[0].rglob("run.json"))
        if len(runs) != 1:
            raise SimEvidenceError(
                f"case {case!r}: expected one run.json in {folders[0].name}, found {len(runs)}"
            )
        recorded = json.loads(runs[0].read_text(encoding="utf-8")).get("verdict")
        if recorded != verdict:
            raise SimEvidenceError(
                f"case {case!r}: run recorded {recorded!r}, expected {verdict!r}"
            )
        item = check_run(
            runs[0],
            simulator=simulator,
            world_id=world_id,
            image_version=image_version,
            expect_end=expect_end,
            expect_boundary_check=expect_boundary_check,
        )
        results.append({**item, "case": case, "verdict": recorded})
    return results


def _case(text: str) -> tuple[str, str]:
    name, sep, verdict = text.partition("=")
    if not sep or not name or not verdict:
        raise argparse.ArgumentTypeError(f"expected NAME=VERDICT, got {text!r}")
    return name, verdict


def summary_line(found: dict[str, Any]) -> str:
    case = f"Case `{found['case']}` ({found['verdict']}): " if "case" in found else ""
    image = found.get("image")
    recorded = ""
    if image:
        ref = f" `{image['ref']}`" if image["ref"] else " (no reference)"
        recorded = f", image `{image['version']}`{ref}"
    if found.get("end"):
        recorded += f", trial ended `{found['end']}`"
    if found.get("boundary_check"):
        recorded += f", boundary check `{found['boundary_check']}`"
    return (
        f"- {case}Simulator `{found['name']}` {found['distribution']} {found['version']}, "
        f"entry point `{found['entry_point']}`: `{found['path']}` "
        f"sha256 `{found['sha256']}`, {found['messages']} `{SIM_TOPIC}` messages{recorded}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--simulator", default="mock")
    parser.add_argument("--world-id")
    parser.add_argument("--image-version")
    parser.add_argument("--expect-end")
    parser.add_argument("--expect-boundary-check")
    parser.add_argument("--artifact-prefix")
    parser.add_argument("--case", type=_case, action="append", default=[])
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    if args.case and not args.artifact_prefix:
        parser.error("--case needs --artifact-prefix")
    try:
        if args.case:
            found = check_cases(
                args.roots,
                prefix=args.artifact_prefix,
                cases=dict(args.case),
                simulator=args.simulator,
                world_id=args.world_id,
                image_version=args.image_version,
                expect_end=args.expect_end,
                expect_boundary_check=args.expect_boundary_check,
            )
        else:
            found = check_results(
                args.roots,
                simulator=args.simulator,
                world_id=args.world_id,
                image_version=args.image_version,
                expect_end=args.expect_end,
                expect_boundary_check=args.expect_boundary_check,
            )
    except SimEvidenceError as exc:
        print(f"System test simulator check failed: {exc}", file=sys.stderr)
        return 1
    lines = ["### System test simulator evidence", *(summary_line(item) for item in found)]
    print("\n".join(lines))
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
