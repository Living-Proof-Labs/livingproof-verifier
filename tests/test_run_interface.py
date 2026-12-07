# SPDX-License-Identifier: Apache-2.0
"""Behaviour tests for the `livingproof verifier run` interface."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT

EVALUATOR_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""


def _descriptor(path: Path, eval_id: str, module: str) -> Path:
    path.write_text(
        json.dumps(
            {
                "id": eval_id,
                "grading": "robot",
                "entrypoint": {"module": module},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A config whose own evaluator cannot run, plus a working evaluator descriptor."""
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "iface_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))

    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    _descriptor(tmp_path / "from-config.json", "from-config", "iface_missing_module")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "iface", "evidence_manifest": "manifest.json"},
                "evaluators": [{"descriptor": "from-config.json"}],
            }
        ),
        encoding="utf-8",
    )
    working = _descriptor(tmp_path / "from-flag.json", "from-flag", "iface_eval")
    return {"config": config, "working": working, "out": tmp_path / "out"}


def _run(*args: str):
    return CliRunner().invoke(verify, ["run", *args])


def _run_json(out: Path) -> dict:
    (path,) = out.glob("*.json")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("prog_name", ["livingproof verifier", "livingproof-verifier"])
def test_help_shows_full_interface(prog_name):
    result = CliRunner().invoke(verify, ["run", "--help"], prog_name=prog_name)
    assert result.exit_code == 0
    assert f"Usage: {prog_name} run" in result.output
    options = ["--config", "--output", "--evaluator", "--scenario", "--robot"]
    positions = [result.output.index(opt) for opt in options]
    assert positions[0] == min(positions), "--config is documented first"
    assert result.output.count("not wired yet") == 2
    assert "Exit codes:" in result.output


@pytest.mark.parametrize(
    ("args", "missing"),
    [(["--output", "out"], "--config"), (["--config", "{config}"], "--output")],
)
def test_config_and_output_are_required(workspace, args, missing):
    args = [a.format(config=workspace["config"]) for a in args]
    result = _run(*args)
    assert result.exit_code == 2
    assert missing in result.output


def test_config_alone_is_used_without_flags(workspace):
    result = _run("--config", str(workspace["config"]), "--output", str(workspace["out"]))
    assert result.exit_code == 1
    assert "from-config" in result.output
    assert not list(workspace["out"].glob("*.json"))


def test_evaluator_flag_overrides_config(workspace):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
    )
    assert result.exit_code == 0, result.output
    doc = _run_json(workspace["out"])
    assert [e["id"] for e in doc["evaluators"]] == ["from-flag"]
    assert doc["verdict"] == "PASS"


def test_evaluator_flag_is_repeatable(workspace, tmp_path):
    second = _descriptor(tmp_path / "second.json", "second", "iface_eval")
    second_spec = json.loads(second.read_text(encoding="utf-8"))
    second_spec["grading"] = "none"
    second.write_text(json.dumps(second_spec), encoding="utf-8")
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        "--evaluator",
        str(second),
    )
    assert result.exit_code == 0, result.output
    assert [e["id"] for e in _run_json(workspace["out"])["evaluators"]] == ["from-flag", "second"]


@pytest.mark.parametrize("flag", ["--scenario", "--robot"])
def test_placeholder_flag_is_accepted_with_a_warning(workspace, flag):
    result = _run(
        "--config",
        str(workspace["config"]),
        "--output",
        str(workspace["out"]),
        "--evaluator",
        str(workspace["working"]),
        flag,
        "placeholder-value",
    )
    assert result.exit_code == 0, result.output
    assert f"{flag} is not wired yet" in result.output
    assert len(list(workspace["out"].glob("*.json"))) == 1
