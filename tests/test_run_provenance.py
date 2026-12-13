# SPDX-License-Identifier: Apache-2.0
"""--commit and --ci-run-url fill run.json provenance.commit and provenance.ci_run_url."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT

SHA = "1" * 40
URL = "https://github.com/Living-Proof-Labs/example/actions/runs/123"
CONFIG_SHA = "2" * 40
CONFIG_URL = "https://ci.example/runs/9"
ENV_NAMES = ("LIVINGPROOF_VERIFIER_COMMIT", "LIVINGPROOF_VERIFIER_CI_RUN_URL")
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


def _setup(tmp_path, monkeypatch, provenance=None):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "provenance_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    descriptor = tmp_path / "evaluator.json"
    descriptor.write_text(
        json.dumps(
            {
                "id": "provenance-eval",
                "grading": "robot",
                "entrypoint": {"module": "provenance_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    config = {
        "format": CONFIG_FORMAT,
        "trial": {"name": "provenance", "evidence_manifest": "manifest.json"},
    }
    if provenance is not None:
        config["provenance"] = provenance
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    out = tmp_path / "out"
    args = [
        "run",
        "--config",
        str(config_path),
        "--output",
        str(out),
        "--evaluator",
        str(descriptor),
    ]
    return args, out


def _provenance(args, out, extra=(), env=None):
    result = CliRunner().invoke(verify, [*args, *extra], env=env)
    assert result.exit_code == 0, result.output
    (run_json,) = Path(out).glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(run_json.parent)
    return json.loads(run_json.read_text(encoding="utf-8"))["provenance"]


def test_options_fill_commit_and_ci_run_url(tmp_path, monkeypatch):
    args, out = _setup(tmp_path, monkeypatch)
    provenance = _provenance(args, out, ["--commit", SHA, "--ci-run-url", URL])
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL


def test_environment_variables_fill_commit_and_ci_run_url(tmp_path, monkeypatch):
    """verify-action and the livingproof image shim pass these as environment variables."""
    args, out = _setup(tmp_path, monkeypatch)
    provenance = _provenance(
        args,
        out,
        env={"LIVINGPROOF_VERIFIER_COMMIT": SHA, "LIVINGPROOF_VERIFIER_CI_RUN_URL": URL},
    )
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL


def test_options_override_the_config_provenance_block(tmp_path, monkeypatch):
    args, out = _setup(
        tmp_path, monkeypatch, provenance={"commit": CONFIG_SHA, "ci_run_url": CONFIG_URL}
    )
    provenance = _provenance(args, out, ["--commit", SHA, "--ci-run-url", URL])
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL


def test_a_flag_beats_its_environment_variable(tmp_path, monkeypatch):
    args, out = _setup(tmp_path, monkeypatch)
    provenance = _provenance(
        args,
        out,
        ["--commit", SHA, "--ci-run-url", URL],
        env={
            "LIVINGPROOF_VERIFIER_COMMIT": CONFIG_SHA,
            "LIVINGPROOF_VERIFIER_CI_RUN_URL": CONFIG_URL,
        },
    )
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL


@pytest.mark.parametrize(
    ("extra", "env"),
    [
        ((), None),
        (("--commit", "", "--ci-run-url", ""), None),
        ((), {"LIVINGPROOF_VERIFIER_COMMIT": "", "LIVINGPROOF_VERIFIER_CI_RUN_URL": ""}),
    ],
)
def test_without_a_value_the_config_block_still_applies(tmp_path, monkeypatch, extra, env):
    args, out = _setup(
        tmp_path, monkeypatch, provenance={"commit": CONFIG_SHA, "ci_run_url": CONFIG_URL}
    )
    provenance = _provenance(args, out, extra, env=env)
    assert provenance["commit"] == CONFIG_SHA
    assert provenance["ci_run_url"] == CONFIG_URL


def test_with_no_value_anywhere_both_fields_are_null(tmp_path, monkeypatch):
    args, out = _setup(tmp_path, monkeypatch)
    provenance = _provenance(args, out)
    assert provenance["commit"] is None
    assert provenance["ci_run_url"] is None


def test_only_one_option_leaves_the_other_from_the_config(tmp_path, monkeypatch):
    args, out = _setup(
        tmp_path, monkeypatch, provenance={"commit": CONFIG_SHA, "ci_run_url": CONFIG_URL}
    )
    provenance = _provenance(args, out, ["--commit", SHA])
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == CONFIG_URL


def test_an_empty_flag_is_unset_so_its_environment_variable_applies(tmp_path, monkeypatch):
    """Vera's L1: an empty --commit / --ci-run-url must not hide the environment variable."""
    args, out = _setup(
        tmp_path, monkeypatch, provenance={"commit": CONFIG_SHA, "ci_run_url": CONFIG_URL}
    )
    provenance = _provenance(
        args,
        out,
        ["--commit", "", "--ci-run-url", ""],
        env={"LIVINGPROOF_VERIFIER_COMMIT": SHA, "LIVINGPROOF_VERIFIER_CI_RUN_URL": URL},
    )
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL


@pytest.mark.parametrize("blank", ["", " ", "\t\n "])
def test_an_empty_or_whitespace_config_value_is_recorded_as_null(tmp_path, monkeypatch, blank):
    """Vera's L2: a configured provenance value that is empty or whitespace-only is unset."""
    args, out = _setup(tmp_path, monkeypatch, provenance={"commit": blank, "ci_run_url": blank})
    provenance = _provenance(args, out)
    assert provenance["commit"] is None
    assert provenance["ci_run_url"] is None


@pytest.mark.parametrize(
    ("extra", "env"),
    [
        (("--commit", "  ", "--ci-run-url", "\t"), None),
        ((), {"LIVINGPROOF_VERIFIER_COMMIT": "  ", "LIVINGPROOF_VERIFIER_CI_RUN_URL": "\t"}),
    ],
)
def test_a_whitespace_only_value_falls_through_and_set_values_are_stripped(
    tmp_path, monkeypatch, extra, env
):
    """Vera's L3: whitespace-only is unset at every level; a set value is recorded stripped."""
    args, out = _setup(
        tmp_path,
        monkeypatch,
        provenance={"commit": f" {CONFIG_SHA}\n", "ci_run_url": f"\t{CONFIG_URL} "},
    )
    provenance = _provenance(args, out, extra, env=env)
    assert provenance["commit"] == CONFIG_SHA
    assert provenance["ci_run_url"] == CONFIG_URL


def test_a_set_flag_is_recorded_stripped(tmp_path, monkeypatch):
    args, out = _setup(tmp_path, monkeypatch)
    provenance = _provenance(args, out, ["--commit", f" {SHA}\n", "--ci-run-url", f"\t{URL} "])
    assert provenance["commit"] == SHA
    assert provenance["ci_run_url"] == URL
