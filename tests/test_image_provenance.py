# SPDX-License-Identifier: Apache-2.0
"""The livingproof image a run ships in is recorded as provenance.image in run.json."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import CONFIG_FORMAT, image_provenance

DIGEST = "sha256:" + "ab" * 32
REF = f"ghcr.io/living-proof-labs/livingproof:6.0.0@{DIGEST}"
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


@pytest.fixture
def args(tmp_path, monkeypatch):
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "image_eval.py").write_text(EVALUATOR_MODULE, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    monkeypatch.delenv("LIVINGPROOF_IMAGE_VERSION", raising=False)
    monkeypatch.delenv("LIVINGPROOF_IMAGE_REF", raising=False)
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    descriptor = tmp_path / "evaluator.json"
    descriptor.write_text(
        json.dumps(
            {
                "id": "image-eval",
                "grading": "robot",
                "entrypoint": {"module": "image_eval"},
                "arguments": ["{evidence_manifest}", "--out", "{result}"],
                "exit_codes": {"0": "result"},
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "format": CONFIG_FORMAT,
                "trial": {"name": "image", "evidence_manifest": "manifest.json"},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    return [
        "run",
        "--config",
        str(config),
        "--output",
        str(out),
        "--evaluator",
        str(descriptor),
    ], out


def _run(args, env):
    cli, out = args
    result = CliRunner().invoke(verify, cli, env=env)
    assert result.exit_code == 0, result.output
    (run_json,) = Path(out).glob("runs/*/run.json")
    verify_run(run_json.parent)
    assert_conforms(run_json.parent)
    return json.loads(run_json.read_text(encoding="utf-8"))["provenance"]


def test_image_version_and_digest_pinned_ref_are_recorded(args):
    """Also guards the livingproof-results>=3.1.0 floor: 3.0.0 refuses provenance.image."""
    provenance = _run(args, {"LIVINGPROOF_IMAGE_VERSION": "6.0.0", "LIVINGPROOF_IMAGE_REF": REF})
    assert provenance["image"] == {"version": "6.0.0", "ref": REF, "digest": DIGEST}


def test_image_without_a_ref_records_only_the_version(args):
    provenance = _run(args, {"LIVINGPROOF_IMAGE_VERSION": "6.0.0"})
    assert provenance["image"] == {"version": "6.0.0"}


def test_run_outside_the_image_has_no_image_and_does_not_fail(args):
    provenance = _run(args, None)
    assert "image" not in provenance


@pytest.mark.parametrize(
    "env",
    [
        {"LIVINGPROOF_IMAGE_VERSION": ""},
        {"LIVINGPROOF_IMAGE_VERSION": "", "LIVINGPROOF_IMAGE_REF": REF},
        {"LIVINGPROOF_IMAGE_REF": REF},
    ],
)
def test_no_image_version_means_no_image_record(env):
    assert image_provenance(env) is None


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "ghcr.io/living-proof-labs/livingproof:6.0.0",
        "ghcr.io/living-proof-labs/livingproof@sha256:abc",
        f"ghcr.io/living-proof-labs/livingproof@{DIGEST}-x",
    ],
)
def test_digest_is_recorded_only_when_the_ref_carries_one(ref):
    image = image_provenance({"LIVINGPROOF_IMAGE_VERSION": "6.0.0", "LIVINGPROOF_IMAGE_REF": ref})
    assert image is not None
    assert "digest" not in image
    assert image.get("ref") == (ref or None)
