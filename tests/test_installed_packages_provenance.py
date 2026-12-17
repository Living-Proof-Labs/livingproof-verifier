# SPDX-License-Identifier: Apache-2.0
"""Verify recording and strict validation of provenance.installed_packages."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import (
    CONFIG_FORMAT,
    INSTALLED_PACKAGES_ENV,
    VerificationExecutionError,
    load_installed_packages,
    run_verification,
)

VALID_SHA_A = "a" * 64
VALID_SHA_B = "0123456789abcdef" * 4

EVALUATOR_MODULE = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path, required=True)
args = parser.parse_args()
json.loads(args.manifest.read_text(encoding="utf-8"))
payload = {
    "format": "livingproof-evaluator-result/2.0.0",
    "evaluator": {"id": "rf", "version": "1.0.0"},
    "conclusion": "PASS",
    "note": "ok",
}
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps(payload), encoding="utf-8")
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "rf_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    monkeypatch.delenv(INSTALLED_PACKAGES_ENV, raising=False)
    cfg = {
        "format": CONFIG_FORMAT,
        "trial": {"name": "walk-hallway"},
        "evaluators": [
            {
                "id": "rf",
                "grading": "robot",
                "entrypoint": {"module": "rf_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
                "result": "livingproof-evaluator-result/2.0.0",
            }
        ],
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return tmp_path, cfg_path


def _write_manifest(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _sample_records() -> list[dict[str, str]]:
    return [
        {
            "name": "livingproof-unitree-g1",
            "version": "1.2.0",
            "wheel": "livingproof_unitree_g1-1.2.0-py3-none-any.whl",
            "sha256": VALID_SHA_A,
        },
        {
            "name": "livingproof-evaluator-scenario",
            "version": "0.9.1+local.1",
            "wheel": "livingproof_evaluator_scenario-0.9.1+local.1-py3-none-any.whl",
            "sha256": VALID_SHA_B,
        },
    ]


def test_run_verification_records_installed_packages_and_validates_run_folder(env):
    root, cfg_path = env
    manifest_path = _write_manifest(root / "installed.json", {"installed": _sample_records()})
    out = root / "out"

    outcome = run_verification(cfg_path, out, installed_packages=manifest_path)

    run = verify_run(out / "runs" / outcome.run_id)
    assert run.manifest["provenance"]["installed_packages"] == _sample_records()


def test_installed_packages_omitted_when_unset_or_whitespace(env, monkeypatch):
    root, cfg_path = env
    out_none = root / "out-none"
    outcome_none = run_verification(cfg_path, out_none)
    run_none = verify_run(out_none / "runs" / outcome_none.run_id)
    assert "installed_packages" not in run_none.manifest["provenance"]

    out_empty = root / "out-empty"
    outcome_empty = run_verification(cfg_path, out_empty, installed_packages="   ")
    run_empty = verify_run(out_empty / "runs" / outcome_empty.run_id)
    assert "installed_packages" not in run_empty.manifest["provenance"]

    monkeypatch.setenv(INSTALLED_PACKAGES_ENV, "")
    out_cli = root / "out-cli"
    result = CliRunner().invoke(
        verify,
        ["run", "--config", str(cfg_path), "--output", str(out_cli)],
    )
    assert result.exit_code == 0, result.output
    run_dirs = list((out_cli / "runs").iterdir())
    assert len(run_dirs) == 1
    run_cli = verify_run(run_dirs[0])
    assert "installed_packages" not in run_cli.manifest["provenance"]


def test_cli_installed_packages_precedence(env, monkeypatch):
    root, cfg_path = env
    env_manifest = _write_manifest(
        root / "env-installed.json",
        {"installed": [_sample_records()[0]]},
    )
    flag_manifest = _write_manifest(
        root / "flag-installed.json",
        {"installed": [_sample_records()[1]]},
    )
    monkeypatch.setenv(INSTALLED_PACKAGES_ENV, str(env_manifest))

    # Empty flag leaves the environment variable active.
    out_env = root / "out-env"
    res_env = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(cfg_path),
            "--output",
            str(out_env),
            "--installed-packages",
            "   ",
        ],
    )
    assert res_env.exit_code == 0, res_env.output
    run_env = verify_run(next((out_env / "runs").iterdir()))
    assert run_env.manifest["provenance"]["installed_packages"] == [_sample_records()[0]]

    # Non-empty flag beats the environment variable.
    out_flag = root / "out-flag"
    res_flag = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(cfg_path),
            "--output",
            str(out_flag),
            "--installed-packages",
            str(flag_manifest),
        ],
    )
    assert res_flag.exit_code == 0, res_flag.output
    run_flag = verify_run(next((out_flag / "runs").iterdir()))
    assert run_flag.manifest["provenance"]["installed_packages"] == [_sample_records()[1]]


def test_load_installed_packages_rejects_missing_and_non_regular_file(tmp_path):
    with pytest.raises(VerificationExecutionError, match="does not exist"):
        load_installed_packages(tmp_path / "missing.json")

    with pytest.raises(VerificationExecutionError, match="not a regular file"):
        load_installed_packages(tmp_path)


def test_load_installed_packages_rejects_legacy_entry_without_wheel_or_sha256(tmp_path):
    legacy = _write_manifest(
        tmp_path / "legacy.json",
        {"installed": [{"name": "livingproof-unitree-g1", "version": "1.2.0"}]},
    )
    with pytest.raises(VerificationExecutionError) as exc_info:
        load_installed_packages(legacy)
    msg = str(exc_info.value)
    assert "livingproof-unitree-g1" in msg
    assert "Upgrade `livingproof`" in msg


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ([], "JSON object"),
        ({}, "non-empty 'installed' list"),
        ({"installed": []}, "non-empty 'installed' list"),
        ({"installed": ["bad"]}, "must be a JSON object"),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "1.0.0",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                        "extra": "unexpected",
                    }
                ]
            },
            "unexpected field",
        ),
        (
            {
                "installed": [
                    {
                        "name": " pkg ",
                        "version": "1.0.0",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid 'name'",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid 'version'",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "1.0.0",
                        "wheel": "dist/pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid wheel filename",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "1.0.0",
                        "wheel": "pkg-1.0.0.tar.gz",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid wheel filename",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "1.0.0",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": "A" * 64,
                    }
                ]
            },
            "invalid sha256",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg name",
                        "version": "1.0.0",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid 'name'",
        ),
        (
            {
                "installed": [
                    {
                        "name": "pkg",
                        "version": "1.0\n0",
                        "wheel": "pkg-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    }
                ]
            },
            "invalid 'version'",
        ),
        (
            {
                "installed": [
                    {
                        "name": "My_Pkg.Name",
                        "version": "1.0.0",
                        "wheel": "my_pkg_name-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_A,
                    },
                    {
                        "name": "my-pkg-name",
                        "version": "1.0.0",
                        "wheel": "my_pkg_name-1.0.0-py3-none-any.whl",
                        "sha256": VALID_SHA_B,
                    },
                ]
            },
            "Duplicate installed-packages entry",
        ),
    ],
)
def test_load_installed_packages_rejects_malformed_payloads(tmp_path, payload, match):
    bad = _write_manifest(tmp_path / "bad.json", payload)
    with pytest.raises(VerificationExecutionError, match=match):
        load_installed_packages(bad)


def test_load_installed_packages_uses_index_label_for_whitespace_name(tmp_path):
    bad = _write_manifest(
        tmp_path / "blank-name.json",
        {
            "installed": [
                {
                    "name": "   ",
                    "version": "1.0.0",
                    "wheel": "pkg-1.0.0-py3-none-any.whl",
                    "sha256": VALID_SHA_A,
                }
            ]
        },
    )
    with pytest.raises(VerificationExecutionError, match="at index 0"):
        load_installed_packages(bad)


def test_load_installed_packages_rejects_invalid_utf8_and_json(tmp_path):
    bad_utf8 = tmp_path / "bytes.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(VerificationExecutionError, match="Could not read"):
        load_installed_packages(bad_utf8)

    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(VerificationExecutionError, match="not valid JSON"):
        load_installed_packages(bad_json)


def test_inconclusive_trial_error_still_records_installed_packages(env, monkeypatch):
    from livingproof_sim import SimInfo

    root, cfg_path = env
    manifest_path = _write_manifest(root / "installed.json", {"installed": _sample_records()})
    out = root / "out-error"

    class FailingSim:
        def setup(self, config):
            return None

        def run(self, trial):
            raise RuntimeError("simulated crash after run started")

        def stop(self):
            return None

    monkeypatch.setattr(
        "livingproof_verifier.runner._resolve_sim_ref",
        lambda ref, *, source, require_version: (
            FailingSim(),
            SimInfo(
                name="mock",
                distribution="livingproof-sim",
                version="0.0.0",
                entry_point="mock",
            ),
            "mock",
        ),
    )

    with pytest.raises(VerificationExecutionError, match="run.json"):
        run_verification(cfg_path, out, sim="mock", media=False, installed_packages=manifest_path)

    run = verify_run(next((out / "runs").iterdir()))
    assert run.manifest["verdict"] == "INCONCLUSIVE"
    assert run.manifest["provenance"]["installed_packages"] == _sample_records()


def test_cli_invalid_installed_packages_fails_before_writing_run_or_result_file(env):
    root, cfg_path = env
    out = root / "out"
    result_file = root / "result.env"
    bad = _write_manifest(root / "bad.json", {"installed": []})

    result = CliRunner().invoke(
        verify,
        [
            "run",
            "--config",
            str(cfg_path),
            "--output",
            str(out),
            "--installed-packages",
            str(bad),
            "--result-file",
            str(result_file),
        ],
    )
    assert result.exit_code == 1
    assert not out.exists()
    assert not result_file.exists()


def test_cli_help_mentions_installed_packages():
    result = CliRunner().invoke(verify, ["run", "--help"])
    assert result.exit_code == 0
    assert "--installed-packages" in result.output
    assert INSTALLED_PACKAGES_ENV in result.output


def test_requires_livingproof_results_installed_packages_floor():
    import tomllib

    from packaging.requirements import Requirement
    from packaging.version import Version

    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = [Requirement(dep) for dep in pyproject["project"]["dependencies"]]
    (results_req,) = [req for req in reqs if req.name == "livingproof-results"]
    assert all(spec.operator != "==" for spec in results_req.specifier)
    assert Version("4.7.0") in results_req.specifier
    assert Version("4.6.0") not in results_req.specifier
    assert Version("4.4.1") not in results_req.specifier

    uv_lock = tomllib.loads((repo_root / "uv.lock").read_text(encoding="utf-8"))
    (locked,) = [pkg for pkg in uv_lock["package"] if pkg["name"] == "livingproof-results"]
    assert Version(locked["version"]) >= Version("4.7.0")
