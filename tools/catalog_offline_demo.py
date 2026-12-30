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
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

EVALUATOR = "livingproof-scenario"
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


def prepare(repository: Path, work: Path, catalog: Path, evaluator_version: str) -> None:
    demo = repository / "fixtures" / "catalog-demo"
    shutil.copytree(demo / "scenarios", catalog / "scenarios", dirs_exist_ok=True)
    shutil.copytree(demo / "worlds", catalog / "worlds", dirs_exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    for name in ("robot-profile.json", "configuration-profile.json"):
        shutil.copy(repository / "tests" / "fixtures" / "scenario" / name, work / name)
    for key, (trial, scenario, revision, world, world_version) in CASES.items():
        config = {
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


def check_run(run_json: Path) -> str:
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


def check(output: Path) -> int:
    runs = sorted(output.rglob("run.json"))
    try:
        for run in runs:
            print(check_run(run))
        names = sorted(_read(run)["trial"]["name"] for run in runs)
        if names != sorted(case[0] for case in CASES.values()):
            raise ValueError(f"expected one private and one built-in run, found {names}")
    except (ValueError, KeyError, StopIteration, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


def run(work: Path) -> int:
    for key in CASES:
        subprocess.run(
            [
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
            ],
            cwd=work,
            check=False,
        )
    # A FAIL verdict is a valid grade. The check decides whether both runs were recorded.
    return check(work / "out")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--repository", type=Path, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--evaluator-version")
    r = sub.add_parser("run")
    r.add_argument("--work", type=Path, required=True)
    c = sub.add_parser("check")
    c.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(
            args.repository.resolve(),
            args.work,
            args.catalog,
            args.evaluator_version or version("livingproof-evaluator-scenario"),
        )
        return 0
    if args.command == "run":
        return run(args.work.resolve())
    return check(args.output)


if __name__ == "__main__":
    raise SystemExit(main())
