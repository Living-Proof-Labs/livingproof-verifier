# SPDX-License-Identifier: Apache-2.0
"""Minimal test-only evaluator implementing the generic CLI contract."""

import argparse
import json
import sys
from importlib.metadata import version
from pathlib import Path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.manifest.is_file():
        print("manifest not found", file=sys.stderr)
        return 2
    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    if data.get("crash"):
        print("simulated evaluator crash", file=sys.stderr)
        return 3
    verdict = data.get("verdict", "PASS")
    result = {
        "format": "livingproof-evaluator-result/2.0.0",
        "evaluator": {
            "id": "fixture-evaluator",
            "version": version("livingproof-fixture-evaluator"),
        },
        "conclusion": verdict,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
