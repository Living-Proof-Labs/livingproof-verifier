# SPDX-License-Identifier: Apache-2.0
"""grade_revision: approved grading late reviews count in a new revision's overall grade."""

import json
import shutil
from hashlib import sha256
from pathlib import Path

import livingproof_results
import pytest
from click.testing import CliRunner
from livingproof_results import GOLDEN_RUN_ID, verify_run

from livingproof_verifier.cli import verify
from livingproof_verifier.update_evaluator import grade_revision, update_evaluators


def _record(folder):
    return {
        path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()
    }


@pytest.fixture
def original(tmp_path):
    folder = Path(livingproof_results.__file__).parent / "golden" / "runs" / GOLDEN_RUN_ID
    copied = Path(shutil.copytree(folder, tmp_path / "original"))
    assert verify_run(copied).manifest["verdict"] == "PASS"
    return copied


def _bundle(root: Path, entries: list[tuple[str, dict]]) -> Path:
    """Write a bundle with one result.json per (id, evaluator fields) entry."""
    index = []
    for identity, fields in entries:
        name = f"evaluators/{identity}/result.json"
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"finding": "fixture only"}\n')
        index.append(
            {
                "evaluator": {"id": identity, "title": identity, "version": "1.0", **fields},
                "files": [
                    {
                        "path": name,
                        "role": "evaluator-result",
                        "title": "Review result",
                        "description": "Recorded review result.",
                    }
                ],
            }
        )
    bundle = root / "bundle.json"
    bundle.write_text(json.dumps(index))
    return bundle


def _digest(folder: Path) -> str:
    return sha256((folder / "run.json").read_bytes()).hexdigest()


def _set_verdict(folder: Path, verdict: str) -> None:
    manifest = json.loads((folder / "run.json").read_text())
    manifest["verdict"] = verdict
    (folder / "run.json").write_text(json.dumps(manifest, indent=2) + "\n")
    verify_run(folder)


@pytest.mark.parametrize(
    ("late", "expected"), [("FAIL", "FAIL"), ("INCONCLUSIVE", "INCONCLUSIVE"), ("PASS", "PASS")]
)
def test_grading_late_review_counts_lowest_verdict(original, tmp_path, late, expected):
    before = _record(original)
    bundle = _bundle(tmp_path / "b", [("review-1", {"verdict": late, "participation": "grading"})])
    out = tmp_path / "r2"
    run = grade_revision(original, bundle, out)
    saved = verify_run(out).manifest
    assert saved == run.manifest
    assert saved["verdict"] == expected
    assert saved["automated_verdict"] == "PASS"
    assert saved["revision"] == 2
    assert saved["id"] == verify_run(original).id
    assert saved["predecessor_sha256"] == _digest(original)
    assert saved["evaluators"][-1]["participation"] == "grading"
    assert _record(original) == before


@pytest.mark.parametrize(
    "fields",
    [
        {"verdict": "FAIL", "participation": "advisory"},
        {"participation": "advisory"},
        {"participation": "instructional"},
        {"verdict": "FAIL"},
        {"verdict": "FAIL", "grading": "none"},
    ],
    ids=["advisory-fail", "advisory-no-verdict", "instructional", "legacy", "legacy-grading-none"],
)
def test_non_grading_entries_do_not_change_the_grade(original, tmp_path, fields):
    bundle = _bundle(tmp_path / "b", [("review-1", fields)])
    out = tmp_path / "r2"
    grade_revision(original, bundle, out)
    saved = verify_run(out).manifest
    assert saved["verdict"] == "PASS"
    assert saved["automated_verdict"] == "PASS"
    assert saved["evaluators"][-1] == {
        "id": "review-1",
        "title": "review-1",
        "version": "1.0",
        **fields,
    }


def test_late_pass_cannot_override_automated_fail(original, tmp_path):
    _set_verdict(original, "FAIL")
    bundle = _bundle(
        tmp_path / "b", [("review-1", {"verdict": "PASS", "participation": "grading"})]
    )
    out = tmp_path / "r2"
    grade_revision(original, bundle, out)
    saved = verify_run(out).manifest
    assert (saved["verdict"], saved["automated_verdict"]) == ("FAIL", "FAIL")


def test_instructional_offer_and_grading_review_in_one_revision(original, tmp_path):
    bundle = _bundle(
        tmp_path / "b",
        [
            ("ai-agent", {"participation": "instructional"}),
            ("review-1", {"verdict": "FAIL", "participation": "grading"}),
        ],
    )
    out = tmp_path / "r2"
    grade_revision(original, bundle, out)
    saved = verify_run(out).manifest
    assert saved["verdict"] == "FAIL"
    assert "verdict" not in saved["evaluators"][-2]


def test_chained_revisions_keep_original_automated_verdict_and_chain_digests(original, tmp_path):
    first_data = _record(original)
    initial = verify_run(original).manifest
    r2_bundle = _bundle(
        tmp_path / "b2",
        [
            ("ai-agent", {"participation": "instructional"}),
            ("review-1", {"verdict": "FAIL", "participation": "grading"}),
        ],
    )
    r2 = tmp_path / "r2"
    grade_revision(original, r2_bundle, r2)
    r2_data = _record(r2)
    r3_bundle = _bundle(
        tmp_path / "b3", [("review-2", {"verdict": "PASS", "participation": "grading"})]
    )
    r3 = tmp_path / "r3"
    grade_revision(r2, r3_bundle, r3)

    second = verify_run(r2).manifest
    third = verify_run(r3).manifest
    assert (second["revision"], third["revision"]) == (2, 3)
    assert third["id"] == initial["id"]
    assert (second["verdict"], third["verdict"]) == ("FAIL", "FAIL")
    assert second["automated_verdict"] == third["automated_verdict"] == "PASS"
    assert second["predecessor_sha256"] == _digest(original)
    assert third["predecessor_sha256"] == _digest(r2)
    assert third["evaluators"][: len(second["evaluators"])] == second["evaluators"]
    assert second["evaluators"][: len(initial["evaluators"])] == initial["evaluators"]
    for name, data in first_data.items():
        if name != Path("run.json"):
            assert (r3 / name).read_bytes() == data
    assert _record(original) == first_data
    assert _record(r2) == r2_data


def test_legacy_late_entry_is_not_promoted_in_later_revision(original, tmp_path):
    legacy = _bundle(tmp_path / "b2", [("old-review", {"verdict": "FAIL", "grading": "none"})])
    r2 = tmp_path / "r2"
    update_evaluators(original, legacy, r2)
    assert verify_run(r2).manifest["verdict"] == "PASS"
    later = _bundle(
        tmp_path / "b3", [("review-2", {"verdict": "PASS", "participation": "grading"})]
    )
    r3 = tmp_path / "r3"
    grade_revision(r2, later, r3)
    saved = verify_run(r3).manifest
    assert saved["verdict"] == "PASS"
    assert saved["automated_verdict"] == "PASS"


@pytest.mark.parametrize(
    "fields",
    [
        {"participation": "instructional", "verdict": "INCONCLUSIVE"},
        {"participation": "grading"},
        {"participation": "grading", "verdict": "NONE"},
        {"participation": "robot", "verdict": "PASS"},
    ],
    ids=["instructional-with-verdict", "grading-without-verdict", "grading-none", "bad-value"],
)
def test_invalid_participation_combinations_are_rejected(original, tmp_path, fields):
    bundle = _bundle(tmp_path / "b", [("review-1", fields)])
    before = _record(original)
    out = tmp_path / "r2"
    with pytest.raises(ValueError):
        grade_revision(original, bundle, out)
    assert not out.exists()
    assert _record(original) == before


def test_update_evaluator_accepts_instructional_offer_without_verdict(original, tmp_path):
    bundle = _bundle(tmp_path / "b", [("ai-agent", {"participation": "instructional"})])
    out = tmp_path / "r2"
    update_evaluators(original, bundle, out)
    saved = verify_run(out).manifest
    assert saved["verdict"] == "PASS"
    assert "automated_verdict" not in saved
    assert "verdict" not in saved["evaluators"][-1]


def test_cli_grade_revision_end_to_end(original, tmp_path):
    bundle = _bundle(
        tmp_path / "b", [("review-1", {"verdict": "FAIL", "participation": "grading"})]
    )
    out = tmp_path / "r2"
    result = CliRunner().invoke(
        verify,
        ["grade-revision", "--run", str(original), "--bundle", str(bundle), "--output", str(out)],
    )
    assert result.exit_code == 0, result.output
    saved = verify_run(out).manifest
    assert f"Run {saved['id']} revision 2 FAIL -> {out}" in result.output

    bad = _bundle(
        tmp_path / "bad", [("review-2", {"participation": "instructional", "verdict": "PASS"})]
    )
    failed = CliRunner().invoke(
        verify,
        [
            "grade-revision",
            "--run",
            str(out),
            "--bundle",
            str(bad),
            "--output",
            str(tmp_path / "r3"),
        ],
    )
    assert failed.exit_code != 0
    assert not (tmp_path / "r3").exists()
