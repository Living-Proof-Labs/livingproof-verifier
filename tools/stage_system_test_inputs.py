# SPDX-License-Identifier: Apache-2.0
"""Stage the inputs of the bounded closed-loop system test (verifier#73).

``stage_system_test_inputs.py --world WORLD.json OUT_DIR`` writes, into ``OUT_DIR``, the folder
the verify workflow uploads as the shared system test's inputs artifact:

- ``config.json``: a closed-loop trial (``trial.duration_s``) whose ``trial.world`` is the
  world document ``world.json``, so the verifier hands the simulator the world's boundaries;
- ``world.json``: a byte copy of WORLD;
- ``manifest.json`` and ``mock-evaluator-pass.json``: the evidence manifest and the mock
  evaluator descriptor the trial grades with (the image provides the ``livingproof_evaluator_mock``
  module the descriptor names).

A world without declared ``boundaries`` is refused: such a trial can never end by crossing an
edge, so the system test would not exercise what it is for.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

CONFIG_FORMAT = "livingproof-verifier-config/2.0.0"
TRIAL = "livingproof-bounded-closed-loop"
DURATION_S = 1.0
CONFIG = "config.json"
# The config for the shared system test mock cases, which run open loop in a world named by
# id and version only. The system test replaces its evaluators with each case mock evaluator.
MOCK_CONFIG = "mock-config.json"
MOCK_TRIAL = "livingproof-integration-fixture"
MOCK_WORLD = {"id": "hallway-open", "version": "0.1.0"}
WORLD = "world.json"
EVALUATOR = "mock-evaluator-pass.json"
DESCRIPTOR = {
    "format": "livingproof-evaluator-implementation/2",
    "id": "mock-evaluator-pass",
    "grading": "none",
    "package": {"name": "livingproof-evaluator"},
    "runtime": {"python": "3.12"},
    "entrypoint": {"module": "livingproof_evaluator_mock"},
    "arguments": ["--mock", "pass", "{evidence_manifest}", "--out", "{result}"],
    "exit_codes": {"0": "result", "2": "refused"},
    "result": "livingproof-evaluator-result/2.0.0",
}


class StageError(Exception):
    """The world cannot be the system test's bounded world."""


def check_world(path: Path) -> dict[str, Any]:
    """Return the world document at ``path``, or raise ``StageError`` unless it declares boundaries."""
    try:
        world = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StageError(f"cannot read the world document {path}: {exc}") from exc
    boundaries = world.get("boundaries") if isinstance(world, dict) else None
    vertices = boundaries.get("vertices") if isinstance(boundaries, dict) else None
    edges = boundaries.get("edges") if isinstance(boundaries, dict) else None
    if not (isinstance(vertices, list) and len(vertices) >= 3 and isinstance(edges, list)):
        raise StageError(f"{path} declares no world boundaries")
    return world


def stage(world: Path, out_dir: Path) -> Path:
    """Write the inputs folder for ``world`` into ``out_dir`` and return its config path."""
    check_world(world)
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(world, out_dir / WORLD)
    (out_dir / EVALUATOR).write_text(json.dumps(DESCRIPTOR, indent=2) + "\n", encoding="utf-8")
    config = {
        "format": CONFIG_FORMAT,
        "trial": {
            "name": TRIAL,
            "world": {"document": WORLD},
            "duration_s": DURATION_S,
        },
        "evaluators": [{"descriptor": EVALUATOR}],
    }
    (out_dir / CONFIG).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    mock_config = {
        "format": CONFIG_FORMAT,
        "trial": {"name": MOCK_TRIAL, "world": MOCK_WORLD},
        "evaluators": [{"descriptor": EVALUATOR}],
    }
    (out_dir / MOCK_CONFIG).write_text(json.dumps(mock_config, indent=2) + "\n", encoding="utf-8")
    return out_dir / CONFIG


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--world", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config = stage(args.world, args.out_dir)
    except StageError as exc:
        print(f"System test inputs not staged: {exc}", file=sys.stderr)
        return 1
    print(f"Staged {config} for world {args.world}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
