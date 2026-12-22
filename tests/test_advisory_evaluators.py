# SPDX-License-Identifier: Apache-2.0
"""Advisory (grading: none, no verdict) evaluators and their {result_dir} outputs."""

import json
from pathlib import Path

import pytest
from livingproof_results import RunWriter, assert_conforms, verify_run

import livingproof_verifier.runner as runner_module
from livingproof_verifier.runner import CONFIG_FORMAT, run_verification

ADVISORY_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
parser.add_argument("--out-dir", action="store_true")
parser.add_argument("--extra-json", action="store_true")
parser.add_argument("--outputs", type=Path)
args = parser.parse_args()
json.loads(args.manifest.read_text(encoding="utf-8"))

out = args.out
folder = out if args.out_dir else args.outputs
if args.out_dir:
    folder.mkdir(parents=True, exist_ok=True)
    result = folder / "result.json"
else:
    result = out
result.write_text(json.dumps({
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": "advisory-eval", "version": "2.0.0", "display_name": "Advisory"},
    "advisory": {"summary": "Health summary.", "details": "Health details.",
                 "details_file": {"uri": "health.json"}},
}), encoding="utf-8")
if args.extra_json:
    (folder / "health.json").write_text(json.dumps({
        "format": "livingproof-evaluator-health/1", "trials": []}), encoding="utf-8")
    (folder / "health.md").write_text("# Health\\n", encoding="utf-8")
    (folder / "charts").mkdir(exist_ok=True)
    (folder / "charts" / "timeline.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><title>Timeline</title></svg>\\n',
        encoding="utf-8")
"""

GRADED_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
parser.add_argument("--verdict", default="PASS")
args = parser.parse_args()
args.out.write_text(json.dumps({
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": "graded-eval", "version": "1.0.0"},
    "conclusion": args.verdict,
}), encoding="utf-8")
"""


@pytest.fixture
def mods(tmp_path, monkeypatch):
    mod_dir = tmp_path / "mods"
    mod_dir.mkdir()
    (mod_dir / "advisory_eval.py").write_text(ADVISORY_MODULE, encoding="utf-8")
    (mod_dir / "graded_eval.py").write_text(GRADED_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mod_dir))
    return tmp_path


def _graded(verdict: str) -> dict:
    return {
        "id": "graded-eval",
        "grading": "robot",
        "entrypoint": {"module": "graded_eval"},
        "arguments": ["{evidence_manifest}", "--out", "{result}", "--verdict", verdict],
        "exit_codes": {"0": "result"},
        "result": "livingproof-evaluator-result/2.0.0",
    }


def _advisory(*, in_dir: bool, extra: bool) -> dict:
    args = ["{evidence_manifest}", "--out", "{result_dir}" if in_dir else "{result}"]
    if in_dir:
        args.append("--out-dir")
    else:
        args += ["--outputs", "{result_dir}"]
    if extra:
        args.append("--extra-json")
    return {
        "id": "advisory-eval",
        "grading": "none",
        "entrypoint": {"module": "advisory_eval"},
        "arguments": args,
        "exit_codes": {"0": "result"},
        "result": "livingproof-evaluator-result/2.0.0",
    }


def _run(base: Path, evaluators: list[dict]):
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "advisory-trial"},
                "provenance": {"commit": "abc1234"},
                "evaluators": evaluators,
            }
        ),
        encoding="utf-8",
    )
    outcome = run_verification(cfg, base / "out")
    verify_run(outcome.result_path.parent)
    assert_conforms(outcome.result_path.parent)
    return outcome


def _entry(outcome, eval_id: str) -> dict:
    (entry,) = [e for e in outcome.result["evaluators"] if e["id"] == eval_id]
    return entry


@pytest.mark.parametrize("in_dir", [False, True])
@pytest.mark.parametrize("graded", ["PASS", "FAIL"])
def test_advisory_evaluator_keeps_run_verdict_and_records_participation(mods, graded, in_dir):
    outcome = _run(
        mods / f"{graded}-{in_dir}",
        [_graded(graded), _advisory(in_dir=in_dir, extra=True)],
    )
    assert outcome.verdict == graded
    assert outcome.result["verdict"] == graded
    entry = _entry(outcome, "advisory-eval")
    assert entry["participation"] == "advisory"
    assert entry["grading"] == "none"
    assert "verdict" not in entry
    graded_entry = _entry(outcome, "graded-eval")
    assert graded_entry["verdict"] == graded
    assert "participation" not in graded_entry


def test_advisory_result_payload_is_preserved_verbatim(mods):
    outcome = _run(mods / "payload", [_graded("PASS"), _advisory(in_dir=False, extra=True)])
    run_dir = outcome.result_path.parent
    (result,) = [
        a
        for a in outcome.result["artifacts"]
        if a["role"] == "evaluator-result" and a["producer"] == "advisory-eval"
    ]
    payload = json.loads((run_dir / result["path"]).read_text(encoding="utf-8"))
    assert payload["advisory"]["summary"] == "Health summary."
    assert payload["advisory"]["details"] == "Health details."


@pytest.mark.parametrize("in_dir", [False, True])
def test_result_dir_outputs_are_evaluator_outputs_with_relative_paths(mods, in_dir):
    outcome = _run(
        mods / f"outputs-{in_dir}", [_graded("PASS"), _advisory(in_dir=in_dir, extra=True)]
    )
    arts = [a for a in outcome.result["artifacts"] if a["producer"] == "advisory-eval"]
    outputs = {a["path"] for a in arts if a["role"] == "evaluator-output"}
    expected = {
        "evaluators/advisory-eval/output/health.md",
        "evaluators/advisory-eval/output/charts/timeline.svg",
    }
    if in_dir:
        expected.add("evaluators/advisory-eval/output/health.json")
        results = {a["path"] for a in arts if a["role"] == "evaluator-result"}
        assert results == {"evaluators/advisory-eval/result.json"}
    else:
        expected.add("evaluators/advisory-eval/output/health.json")
    assert outputs == expected
    run_dir = outcome.result_path.parent
    for path in expected:
        assert (run_dir / path).is_file()


def test_grading_none_evaluator_with_a_verdict_still_counts(mods):
    graded_none = {**_graded("FAIL"), "id": "none-eval", "grading": "none"}
    outcome = _run(mods / "none-fail", [_graded("PASS"), graded_none])
    assert outcome.verdict == "FAIL"
    entry = _entry(outcome, "none-eval")
    assert entry["verdict"] == "FAIL"
    assert "participation" not in entry


def test_robot_graded_evaluator_without_verdict_stays_inconclusive(mods):
    silent = {
        **_advisory(in_dir=False, extra=False),
        "id": "advisory-eval",
        "grading": "robot",
    }
    outcome = _run(mods / "robot-silent", [silent])
    assert outcome.verdict == "INCONCLUSIVE"
    entry = _entry(outcome, "advisory-eval")
    assert entry["verdict"] == "INCONCLUSIVE"
    assert "participation" not in entry


class _OlderRunWriter(RunWriter):
    """A RunWriter like livingproof-results before 4.8.0: no `participation`."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls: list[dict] = []

    def add_evaluator(  # type: ignore[override]
        self,
        evaluator_id: str,
        *,
        title: str,
        version: str,
        verdict: str | None = None,
        description: str | None = None,
        grading: str | None = None,
        result_format: str | None = None,
        reasons=None,
    ) -> dict:
        self.calls.append({"id": evaluator_id, "verdict": verdict})
        return super().add_evaluator(
            evaluator_id,
            title=title,
            version=version,
            verdict=verdict,
            description=description,
            grading=grading,
            result_format=result_format,
            reasons=reasons,
        )


def test_advisory_fallback_on_writer_without_participation(mods, monkeypatch):
    writers: list[_OlderRunWriter] = []

    def factory(*args, **kwargs):
        writer = _OlderRunWriter(*args, **kwargs)
        writers.append(writer)
        return writer

    monkeypatch.setattr(runner_module, "RunWriter", factory)
    outcome = _run(mods / "older-writer", [_graded("PASS"), _advisory(in_dir=True, extra=True)])
    assert outcome.verdict == "PASS"
    assert outcome.result["verdict"] == "PASS"
    entry = _entry(outcome, "advisory-eval")
    assert entry["verdict"] == "NONE"
    assert entry["grading"] == "none"
    assert "participation" not in entry
    assert _entry(outcome, "graded-eval")["verdict"] == "PASS"
    calls = [w_call for w in writers for w_call in w.calls if w_call["id"] == "advisory-eval"]
    assert calls == [{"id": "advisory-eval", "verdict": "NONE"}]
