# SPDX-License-Identifier: Apache-2.0
"""Each run is written as runs/<id>/ through the livingproof-results writer."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import open_run, verify_run
from livingproof_results import store as results_store

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT, VerificationExecutionError, run_verification

SRC = Path(__file__).resolve().parents[1] / "src" / "livingproof_verifier"

EVALUATOR_MODULE = """
import argparse, json, sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
parser.add_argument("--out-dir", type=Path)
args = parser.parse_args()
data = json.loads(args.manifest.read_text(encoding="utf-8"))
payload = {
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": "rf", "version": "9.9.9"},
    "conclusion": data.get("verdict", "PASS"),
    "note": data.get("note", ""),
}
if args.out:
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload), encoding="utf-8")
if args.out_dir:
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "trial-a.json").write_text(json.dumps(payload), encoding="utf-8")
    (args.out_dir / "trial-b.json").write_text(json.dumps(payload), encoding="utf-8")
    (args.out_dir / "thresholds.json").write_text('{"max_error": 0.5}', encoding="utf-8")
    (args.out_dir / "walk.mp4").write_bytes(b"fake-video")
    (args.out_dir / "frames").mkdir(exist_ok=True)
    (args.out_dir / "frames" / "0001.png").write_bytes(b"fake-frame")
"""


@pytest.fixture
def evaluator_env(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "rf_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    return tmp_path


def _config(base: Path, *, mode: str = "result", manifest: dict | None = None) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.json").write_text(json.dumps(manifest or {}), encoding="utf-8")
    target = "{result}" if mode == "result" else "{result_dir}"
    flag = "--out" if mode == "result" else "--out-dir"
    cfg = {
        "format": CONFIG_FORMAT,
        "trial": {"name": "walk-hallway", "evidence_manifest": "manifest.json"},
        "provenance": {"commit": "abc1234"},
        "evaluators": [
            {
                "id": "rf",
                "grading": "robot",
                "entrypoint": {"module": "rf_eval"},
                "arguments": ["{evidence_manifest}", flag, target],
                "exit_codes": {"0": "result"},
                "result": "livingproof-evaluator-result/2.0.0",
            }
        ],
    }
    path = base / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def _paths(run) -> dict[str, str]:
    return {a.role + ":" + a.path: a.media_type for a in run.artifacts}


def test_run_is_written_as_a_verifiable_run_folder(evaluator_env):
    out = evaluator_env / "out"
    outcome = run_verification(_config(evaluator_env / "a"), out)

    folder = out / "runs" / outcome.run_id
    assert outcome.result_path == folder / "run.json"
    run = verify_run(folder)
    assert run.id == outcome.run_id
    assert run.manifest["trial"] == {"name": "walk-hallway"}
    assert run.manifest["verdict"] == "PASS"
    assert run.manifest["provenance"]["commit"] == "abc1234"
    assert run.manifest["started_at"].endswith("Z")
    (evaluator,) = run.manifest["evaluators"]
    assert (evaluator["id"], evaluator["version"], evaluator["grading"]) == ("rf", "9.9.9", "robot")
    (result,) = run.find(role="evaluator-result", evaluator="rf", trial="walk-hallway")
    assert evaluator["artifacts"] == [result.id]
    assert result.path == "evaluators/rf/walk-hallway.json"
    assert result.media_type == "application/json"
    assert [e["id"] for e in results_store.list_runs(out)] == [outcome.run_id]


def test_evidence_manifest_is_registered_inside_the_run_folder(evaluator_env):
    out = evaluator_env / "out"
    outcome = run_verification(_config(evaluator_env / "a", manifest={"verdict": "PASS"}), out)
    run = open_run(out / "runs" / outcome.run_id)
    (manifest,) = run.find(role="evidence-manifest")
    assert manifest.trial == "walk-hallway"
    assert run.path(manifest).is_relative_to(out / "runs" / outcome.run_id)
    assert json.loads(run.path(manifest).read_text(encoding="utf-8")) == {"verdict": "PASS"}


def test_result_dir_outputs_thresholds_and_media_are_registered(evaluator_env):
    out = evaluator_env / "out"
    outcome = run_verification(_config(evaluator_env / "a", mode="dir"), out)
    run = verify_run(out / "runs" / outcome.run_id)

    results = run.find(role="evaluator-result", evaluator="rf")
    assert sorted(a.path for a in results) == [
        "evaluators/rf/trial-a.json",
        "evaluators/rf/trial-b.json",
    ]
    assert sorted(a.trial for a in results) == ["trial-a", "trial-b"]
    (thresholds,) = run.find(role="thresholds", evaluator="rf")
    assert json.loads(run.path(thresholds).read_text(encoding="utf-8")) == {"max_error": 0.5}
    outputs = {a.path: a.media_type for a in run.find(role="evaluator-output", evaluator="rf")}
    assert outputs == {
        "evaluators/rf/output/walk.mp4": "video/mp4",
        "evaluators/rf/output/frames/0001.png": "image/png",
    }
    (evaluator,) = run.manifest["evaluators"]
    assert len(evaluator["artifacts"]) == 5
    assert not (out / "evaluator-results").exists()


def test_two_runs_in_the_same_output_keep_separate_intact_results(evaluator_env):
    out = evaluator_env / "out"
    first = run_verification(_config(evaluator_env / "a", manifest={"verdict": "PASS"}), out)
    second = run_verification(_config(evaluator_env / "b", manifest={"verdict": "FAIL"}), out)
    assert first.run_id != second.run_id

    for outcome, expected in ((first, "PASS"), (second, "FAIL")):
        run = verify_run(out / "runs" / outcome.run_id)
        (result,) = run.find(role="evaluator-result", evaluator="rf")
        assert json.loads(run.path(result).read_text(encoding="utf-8"))["conclusion"] == expected
        assert run.manifest["verdict"] == expected
    assert sorted(e["id"] for e in results_store.list_runs(out)) == sorted(
        [first.run_id, second.run_id]
    )


def test_failed_execution_leaves_the_output_untouched(evaluator_env):
    out = evaluator_env / "out"
    run_verification(_config(evaluator_env / "a"), out)
    before = sorted(p.relative_to(out).as_posix() for p in out.rglob("*"))

    broken = _config(evaluator_env / "b")
    cfg = json.loads(broken.read_text(encoding="utf-8"))
    cfg["evaluators"][0]["exit_codes"] = {"0": "result", "1": "failed"}
    cfg["evaluators"][0]["arguments"] = ["{evidence_manifest}", "--bogus-flag"]
    broken.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(VerificationExecutionError):
        run_verification(broken, out)
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*")) == before


def test_unusable_evaluator_id_is_an_execution_error(evaluator_env):
    config = _config(evaluator_env / "a")
    cfg = json.loads(config.read_text(encoding="utf-8"))
    cfg["evaluators"][0]["id"] = "a/b"
    config.write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="Cannot record"):
        run_verification(config, evaluator_env / "out")
    assert not (evaluator_env / "out").exists()


@pytest.mark.parametrize("mode", ["result", "dir"])
def test_symlink_in_evaluator_output_is_refused_and_output_untouched(evaluator_env, mode):
    out = evaluator_env / "out"
    run_verification(_config(evaluator_env / "a"), out)
    before = {
        p.relative_to(out).as_posix(): p.read_bytes() if p.is_file() else None
        for p in out.rglob("*")
    }
    secret = evaluator_env / "outside.json"
    # Valid result JSON, so following the link would silently record bytes from outside.
    secret.write_text('{"conclusion": "PASS", "from": "outside"}', encoding="utf-8")
    mods = evaluator_env / "mods"
    (mods / "link_eval.py").write_text(
        EVALUATOR_MODULE
        + f"""
target = args.out if args.out else args.out_dir / "leak.txt"
if args.out:
    target.unlink()
target.symlink_to({str(secret)!r})
""",
        encoding="utf-8",
    )
    config = _config(evaluator_env / "b", mode=mode)
    cfg = json.loads(config.read_text(encoding="utf-8"))
    cfg["evaluators"][0]["entrypoint"]["module"] = "link_eval"
    config.write_text(json.dumps(cfg), encoding="utf-8")

    with pytest.raises(VerificationExecutionError, match="symlinks"):
        run_verification(config, out)
    after = {
        p.relative_to(out).as_posix(): p.read_bytes() if p.is_file() else None
        for p in out.rglob("*")
    }
    assert after == before


@pytest.mark.parametrize(
    ("mode", "up"),
    [("result", 1), ("dir", 0), ("result", 2)],
    ids=["result-folder", "result-dir", "evaluators-folder"],
)
def test_output_folder_replaced_by_a_symlink_is_refused_and_output_untouched(
    evaluator_env, mode, up
):
    out = evaluator_env / "out"
    run_verification(_config(evaluator_env / "a"), out)
    before = {
        p.relative_to(out).as_posix(): p.read_bytes() if p.is_file() else None
        for p in out.rglob("*")
    }
    outside = evaluator_env / "outside"
    outside.mkdir()
    # Valid result JSON under both names, so following the folder link would record it.
    for name in ("result.json", "t9.json", "0/result.json"):
        (outside / name).parent.mkdir(exist_ok=True)
        (outside / name).write_text('{"conclusion": "PASS", "from": "outside"}', encoding="utf-8")
    mods = evaluator_env / "mods"
    (mods / "folder_link_eval.py").write_text(
        EVALUATOR_MODULE
        + f"""
import shutil
folder = args.out.parents[{up} - 1] if args.out else args.out_dir
shutil.rmtree(folder)
folder.symlink_to({str(outside)!r}, target_is_directory=True)
""",
        encoding="utf-8",
    )
    config = _config(evaluator_env / "b", mode=mode)
    cfg = json.loads(config.read_text(encoding="utf-8"))
    cfg["evaluators"][0]["entrypoint"]["module"] = "folder_link_eval"
    config.write_text(json.dumps(cfg), encoding="utf-8")

    with pytest.raises(VerificationExecutionError, match="symlink"):
        run_verification(config, out)
    after = {
        p.relative_to(out).as_posix(): p.read_bytes() if p.is_file() else None
        for p in out.rglob("*")
    }
    assert after == before
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")) == [
        "0",
        "0/result.json",
        "result.json",
        "t9.json",
    ]


def test_cli_result_file_points_at_run_json_in_the_run_folder(evaluator_env):
    out = evaluator_env / "out"
    result_file = evaluator_env / "result.env"
    cli = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(_config(evaluator_env / "a")),
            "--output",
            str(out),
            "--result-file",
            str(result_file),
        ],
    )
    assert cli.exit_code == 0, cli.output
    values = dict(line.split("=", 1) for line in result_file.read_text("utf-8").splitlines())
    run_json = Path(values["run_json"])
    assert run_json == out / "runs" / values["run_id"] / "run.json"
    assert str(run_json) in cli.output


@pytest.mark.parametrize("needle", ["evaluator-results", "result_refs", "evidence_references"])
def test_verifier_source_has_no_private_layout_or_reference_building(needle):
    offenders = [p.name for p in SRC.glob("*.py") if needle in p.read_text(encoding="utf-8")]
    assert offenders == []
