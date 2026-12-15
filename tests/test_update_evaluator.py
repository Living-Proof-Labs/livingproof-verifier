# SPDX-License-Identifier: Apache-2.0
import json
import shutil
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import GOLDEN_RUN_ID, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.update_evaluator import update_evaluators


def _record(folder):
    return {
        path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()
    }


@pytest.fixture
def original(tmp_path):
    import livingproof_results

    folder = Path(livingproof_results.__file__).parent / "golden" / "runs" / GOLDEN_RUN_ID
    return Path(shutil.copytree(folder, tmp_path / "original"))


def _bundle(root, identity):
    names = [f"evaluators/{identity}/result.json", f"evaluators/{identity}/output/proof.txt"]
    payloads = [b'{"finding": "fixture only"}\n', b"recorded review evidence\n"]
    files = []
    for index, (name, payload) in enumerate(zip(names, payloads, strict=True)):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        files.append(
            {
                "path": name,
                "role": "evaluator-result" if index == 0 else "evaluator-output",
                "title": path.name,
                "description": "Test result or its declared evidence.",
            }
        )
    index = root / "bundle.json"
    index.write_text(
        json.dumps(
            [
                {
                    "evaluator": {
                        "id": identity,
                        "title": identity,
                        "version": "1.0",
                        "verdict": "FAIL",
                        "grading": "none",
                    },
                    "files": files,
                }
            ]
        )
    )
    return index


def test_two_cli_updates_keep_old_files_and_grade(original, tmp_path):
    initial = verify_run(original)
    first_data = _record(original)
    previous = original
    for revision in (2, 3):
        before = _record(previous)
        identity = f"review-{revision}"
        bundle = _bundle(tmp_path / f"bundle-{revision}", identity)
        out = tmp_path / f"revision-{revision}"
        result = CliRunner().invoke(
            verify,
            [
                "update-evaluator",
                "--run",
                str(previous),
                "--bundle",
                str(bundle),
                "--output",
                str(out),
            ],
        )
        assert result.exit_code == 0, result.output
        assert _record(previous) == before
        assert _record(original) == first_data
        updated = verify_run(out)
        assert updated.id == initial.id
        assert updated.manifest["revision"] == revision
        assert updated.manifest["verdict"] == initial.manifest["verdict"]
        assert updated.manifest["trial"] == initial.manifest["trial"]
        assert [row["id"] for row in updated.manifest["evaluators"][-(revision - 1) :]] == [
            f"review-{i}" for i in range(2, revision + 1)
        ]
        for name, data in before.items():
            if name != Path("run.json"):
                assert (out / name).read_bytes() == data
        proof = updated.artifact(f"evaluators/{identity}/output/proof.txt")
        data = updated.path(proof).read_bytes()
        assert (proof.sha256, proof.size_bytes, proof.producer) == (
            sha256(data).hexdigest(),
            len(data),
            identity,
        )
        previous = out


@pytest.mark.parametrize("problem", ["escape", "symbolic", "missing", "collision", "verdict"])
def test_bad_update_leaves_no_successor(original, tmp_path, problem):
    identity = (
        verify_run(original).manifest["evaluators"][0]["id"] if problem == "collision" else "review"
    )
    bundle = _bundle(tmp_path / "bundle", identity)
    data = json.loads(bundle.read_bytes())
    if problem == "escape":
        data[0]["files"][1]["path"] = f"evaluators/{identity}/output/../../outside"
    elif problem in {"symbolic", "missing"}:
        proof = bundle.parent / data[0]["files"][1]["path"]
        proof.unlink()
        if problem == "symbolic":
            proof.symlink_to(original / "run.json")
    elif problem == "verdict":
        data[0]["evaluator"]["verdict"] = "INVALID"
    bundle.write_text(json.dumps(data))
    before = _record(original)
    output = tmp_path / "revision"
    with pytest.raises((ValueError, OSError)):
        update_evaluators(original, bundle, output)
    assert not output.exists()
    assert _record(original) == before
