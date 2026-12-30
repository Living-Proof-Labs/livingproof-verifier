# SPDX-License-Identifier: Apache-2.0
"""The verifier records the scenario spec hash and stages recorded copies for live grading (#276)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from livingproof_verifier.live import LIVE_PROTOCOL
from livingproof_verifier.runner import run_verification
from test_catalog_paths import BUILTIN, _config, _run, _run_dir, workspace  # noqa: F401

LIVE_DUMP = """
import json
import sys
from pathlib import Path


def main() -> int:
    out = Path(sys.argv[sys.argv.index('--out') + 1])
    begin = None
    for raw in sys.stdin:
        msg = json.loads(raw)
        if msg['type'] == 'begin':
            begin = msg
    if '--live' in sys.argv:
        Path(__file__).with_name('begin.json').write_text(json.dumps(begin), encoding='utf-8')
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        'format': 'livingproof-evaluator-result/2.0.0',
        'evaluator': {'version': '1.0.0', 'display_name': 'Begin Dump'},
        'verdict': 'PASS',
    }), encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
"""


def _manifest(run_dir: Path) -> dict:
    return json.loads((run_dir / "evidence-manifest" / "manifest.json").read_text(encoding="utf-8"))


def test_evidence_manifest_records_the_scenario_spec_sha256(workspace):  # noqa: F811
    outcome = _run(workspace, BUILTIN)
    run_dir = _run_dir(outcome)
    recorded = (run_dir / "scenario" / "parameters.json").read_bytes()
    manifest = _manifest(run_dir)
    assert manifest["scenario_spec"]["sha256"] == hashlib.sha256(recorded).hexdigest()
    run_doc = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    assert manifest["scenario_spec"]["sha256"] == run_doc["scenario"]["sha256"]


def test_live_begin_names_the_recorded_scenario_and_world_copies(workspace):  # noqa: F811
    plugin = workspace["root"] / "spy-plugin"
    (plugin / "begin_dump.py").write_text(LIVE_DUMP, encoding="utf-8")
    config = _config(workspace)
    descriptor = workspace["dir"] / "eval.json"
    spec = json.loads(descriptor.read_text(encoding="utf-8"))
    spec["entrypoint"] = {"module": "begin_dump"}
    spec["live"] = {
        "protocol": LIVE_PROTOCOL,
        "arguments": ["--live", "--out", "{result}"],
        "can_end_trial": False,
    }
    descriptor.write_text(json.dumps(spec), encoding="utf-8")
    outcome = run_verification(config, workspace["out"], robot="mock", sim="spy", scenario=BUILTIN)
    run_dir = _run_dir(outcome)
    begin = json.loads((plugin / "begin.json").read_text(encoding="utf-8"))
    inputs = begin["recorded_inputs"]
    assert (
        inputs["scenario"]["sha256"]
        == hashlib.sha256((run_dir / "scenario" / "parameters.json").read_bytes()).hexdigest()
    )
    assert (
        inputs["world"]["sha256"]
        == hashlib.sha256((run_dir / "world" / "world.json").read_bytes()).hexdigest()
    )
    assert Path(inputs["scenario"]["path"]).is_absolute()
    assert Path(inputs["world"]["path"]).is_absolute()
