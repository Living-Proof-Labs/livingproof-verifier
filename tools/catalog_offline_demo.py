# SPDX-License-Identifier: Apache-2.0
"""Offline catalog demo graded by the scenario evaluator on real pose data (#180).

prepare --repository DIR --work DIR --catalog DIR
run     --work DIR
check   --output DIR

The demo delivers a private customer scenario and world through absolute catalog paths beside
the built-in catalog, runs both with Unitree G1 in MuJoCo, and checks that the scenario evaluator
graded each run from its recorded copies and that the robot moved along the recorded route.
An honest FAIL is still a valid scenario grade; the check does not require PASS.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import os
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

EVALUATOR = "livingproof-scenario"
ENV_COMMIT = "LIVINGPROOF_VERIFIER_COMMIT"
ENV_CI_RUN_URL = "LIVINGPROOF_VERIFIER_CI_RUN_URL"
CASES = {
    "private": (
        "offline-private-customer-doorway-80cm",
        "customer-doorway-80cm",
        "0.1.0",
        "customer-doorway-80cm",
        "0.1.0",
    ),
    "builtin": ("offline-builtin-walk-hallway", "walk-hallway", "0.2.0", "hallway-open", "0.2.0"),
}


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _resolve_provenance(
    commit: str | None, ci_run_url: str | None
) -> tuple[str | None, str | None]:
    return (
        _clean_optional(commit) or _clean_optional(os.environ.get(ENV_COMMIT)),
        _clean_optional(ci_run_url) or _clean_optional(os.environ.get(ENV_CI_RUN_URL)),
    )


def prepare(
    repository: Path,
    work: Path,
    catalog: Path,
    evaluator_version: str,
    commit: str | None = None,
    ci_run_url: str | None = None,
) -> None:
    demo = repository / "fixtures" / "catalog-demo"
    shutil.copytree(demo / "scenarios", catalog / "scenarios", dirs_exist_ok=True)
    shutil.copytree(demo / "worlds", catalog / "worlds", dirs_exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    for name in ("robot-profile.json", "configuration-profile.json"):
        shutil.copy(repository / "tests" / "fixtures" / "scenario" / name, work / name)
    provenance: dict[str, str] = {}
    clean_commit = _clean_optional(commit)
    clean_url = _clean_optional(ci_run_url)
    if clean_commit is not None:
        provenance["commit"] = clean_commit
    if clean_url is not None:
        provenance["ci_run_url"] = clean_url
    for key, (trial, scenario, revision, world, world_version) in CASES.items():
        config: dict[str, Any] = {
            "format": "livingproof-verifier-config/2.0.0",
            "catalog": {
                "scenarios": [str(catalog / "scenarios")],
                "worlds": [str(catalog / "worlds")],
            },
            "trial": {
                "name": trial,
                "scenario": f"{scenario}@{revision}",
                "world": {"id": world, "version": world_version},
                "robot_profile": "robot-profile.json",
                "configuration_profile": "configuration-profile.json",
            },
            "evaluators": [
                {"package": "livingproof-evaluator-scenario", "version": evaluator_version}
            ],
        }
        if provenance:
            config["provenance"] = dict(provenance)
        (work / f"{key}-config.json").write_text(
            json.dumps(config, indent=2) + "\n", encoding="utf-8"
        )


def _distance_to_route(point: list[float], route: list[list[float]]) -> float:
    best = math.inf
    px, py = point[0], point[1]
    for a, b in itertools.pairwise(route):
        ax, ay = a[0], a[1]
        dx, dy = b[0] - ax, b[1] - ay
        length = dx * dx + dy * dy
        t = 0.0 if length == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
        best = min(best, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return best


def check_run(
    run_json: Path,
    *,
    expected_commit: str | None = None,
    expected_ci_run_url: str | None = None,
    require_provenance: bool = False,
) -> str:
    run_dir = run_json.parent
    run = _read(run_json)
    trial_name = run["trial"]["name"]
    expected = {case[0]: case for case in CASES.values()}
    if trial_name not in expected:
        raise ValueError(f"unexpected trial name {trial_name!r}")
    _, scenario, revision, world_id, world_version = expected[trial_name]

    provenance = run["provenance"]
    if provenance["simulator"]["name"] != "mujoco":
        raise ValueError(f"{trial_name}: simulator is not mujoco")
    if provenance["robot"]["distribution"] != "livingproof-unitree-g1":
        raise ValueError(f"{trial_name}: robot is not unitree-g1")
    commit = provenance.get("commit")
    ci_run_url = provenance.get("ci_run_url")
    if require_provenance:
        if not isinstance(commit, str) or not commit.strip():
            raise ValueError(f"{trial_name}: provenance.commit is missing")
        if not isinstance(ci_run_url, str) or not ci_run_url.strip():
            raise ValueError(f"{trial_name}: provenance.ci_run_url is missing")
    if expected_commit is not None and commit != expected_commit:
        raise ValueError(
            f"{trial_name}: provenance.commit {commit!r} does not match expected {expected_commit!r}"
        )
    if expected_ci_run_url is not None and ci_run_url != expected_ci_run_url:
        raise ValueError(
            f"{trial_name}: provenance.ci_run_url {ci_run_url!r} "
            f"does not match expected {expected_ci_run_url!r}"
        )
    if [e["id"] for e in run["evaluators"]] != [EVALUATOR]:
        raise ValueError(f"{trial_name}: not graded only by the scenario evaluator")

    scenario_path = run_dir / "scenario" / "parameters.json"
    world_path = run_dir / "world" / "world.json"
    manifest_path = run_dir / "evidence-manifest" / "manifest.json"
    manifest = _read(manifest_path)
    if (run["scenario"]["id"], run["scenario"]["version"]) != (scenario, revision):
        raise ValueError(f"{trial_name}: unexpected scenario")
    if (run["world"]["id"], run["world"]["version"]) != (world_id, world_version):
        raise ValueError(f"{trial_name}: unexpected world")
    if _sha(scenario_path) != run["scenario"]["sha256"]:
        raise ValueError(f"{trial_name}: recorded scenario copy does not match run.json")
    if manifest.get("scenario_spec", {}).get("sha256") != run["scenario"]["sha256"]:
        raise ValueError(f"{trial_name}: evidence manifest does not record the scenario hash")
    if _sha(world_path) != run["world"]["sha256"]:
        raise ValueError(f"{trial_name}: recorded world copy does not match run.json")

    spec = _read(scenario_path)
    world = _read(world_path)
    route_name = spec["places"]["route"]
    route = next(p["points"] for p in world["places"] if p["name"] == route_name)
    trial = _read(manifest_path.parent / manifest["trial"]["path"])
    observations = trial["observations"] if isinstance(trial, dict) else trial
    positions = [
        o["values"]["base_pose"]["position"]
        for o in observations
        if isinstance(o["values"].get("base_pose"), dict)
    ]
    if len(positions) < 2:
        raise ValueError(f"{trial_name}: no recorded base pose")
    travelled = math.hypot(positions[-1][0] - positions[0][0], positions[-1][1] - positions[0][1])
    if travelled <= 0.1 or max(p[2] for p in positions) <= 0.1:
        raise ValueError(f"{trial_name}: recorded base did not move above the floor")

    result_artifact = next(
        a
        for a in run["artifacts"]
        if a["role"] == "evaluator-result" and a["producer"] == EVALUATOR
    )
    result = _read(run_dir / result_artifact["path"])
    steps = [(s["id"], s["verdict"]) for s in result["scenario"]["steps"]]
    if not steps:
        raise ValueError(f"{trial_name}: scenario evaluator recorded no steps")
    start_distance = _distance_to_route(positions[0], route)
    return (
        f"{trial_name}: verdict {run['verdict']}; evaluator {EVALUATOR} "
        f"{run['evaluators'][0]['version']}; {len(positions)} base poses from "
        f"{[round(v, 3) for v in positions[0]]} to {[round(v, 3) for v in positions[-1]]}; "
        f"route {route_name} ({manifest['parameters']['route_length']} m, "
        f"start {start_distance:.3f} m from it); steps {steps}"
    )


def check(
    output: Path,
    *,
    expected_commit: str | None = None,
    expected_ci_run_url: str | None = None,
    require_provenance: bool = False,
) -> int:
    runs = sorted(output.rglob("run.json"))
    try:
        for run_path in runs:
            print(
                check_run(
                    run_path,
                    expected_commit=expected_commit,
                    expected_ci_run_url=expected_ci_run_url,
                    require_provenance=require_provenance,
                )
            )
        names = sorted(_read(run_path)["trial"]["name"] for run_path in runs)
        if names != sorted(case[0] for case in CASES.values()):
            raise ValueError(f"expected one private and one built-in run, found {names}")
    except (ValueError, KeyError, StopIteration, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


def run(work: Path, commit: str | None = None, ci_run_url: str | None = None) -> int:
    resolved_commit, resolved_ci_run_url = _resolve_provenance(commit, ci_run_url)
    for key in CASES:
        cmd = [
            str(Path(sys.executable).with_name("livingproof-verifier")),
            "run",
            "--config",
            f"{key}-config.json",
            "--output",
            "out",
            "--robot",
            "unitree-g1",
            "--sim",
            "mujoco",
            "--no-media",
        ]
        if resolved_commit is not None:
            cmd.extend(["--commit", resolved_commit])
        if resolved_ci_run_url is not None:
            cmd.extend(["--ci-run-url", resolved_ci_run_url])
        subprocess.run(
            cmd,
            cwd=work,
            check=False,
        )
    # A FAIL verdict is a valid grade. The check decides whether both runs were recorded.
    return check(
        work / "out",
        expected_commit=resolved_commit,
        expected_ci_run_url=resolved_ci_run_url,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--repository", type=Path, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--evaluator-version")
    p.add_argument("--commit")
    p.add_argument("--ci-run-url")
    r = sub.add_parser("run")
    r.add_argument("--work", type=Path, required=True)
    r.add_argument("--commit")
    r.add_argument("--ci-run-url")
    c = sub.add_parser("check")
    c.add_argument("--output", type=Path, required=True)
    c.add_argument("--commit")
    c.add_argument("--ci-run-url")
    c.add_argument("--require-provenance", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(
            args.repository.resolve(),
            args.work,
            args.catalog,
            args.evaluator_version or version("livingproof-evaluator-scenario"),
            commit=args.commit,
            ci_run_url=args.ci_run_url,
        )
        return 0
    if args.command == "run":
        return run(args.work.resolve(), commit=args.commit, ci_run_url=args.ci_run_url)
    return check(
        args.output,
        expected_commit=_clean_optional(args.commit),
        expected_ci_run_url=_clean_optional(args.ci_run_url),
        require_provenance=args.require_provenance,
    )


if __name__ == "__main__":
    raise SystemExit(main())
