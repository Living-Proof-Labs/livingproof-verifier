# SPDX-License-Identifier: Apache-2.0
"""The system test fails unless its runs used the mock simulator (#33).

``tools/check_system_sim.py`` is run by the ``system-test-sim-evidence`` job on the
results the shared livingproof system test uploads. These tests drive it with real
verifier runs (with and without ``--sim mock``) and check the workflow wiring and pin.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest

from livingproof_verifier.runner import CONFIG_FORMAT, run_verification

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_system_sim", ROOT / "tools/check_system_sim.py"
)
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)

WORLD = {"id": "hallway-open", "version": "0.1.0"}
TRIAL = "livingproof-integration-fixture"
SIM_PATH = f"trials/{TRIAL}/observation/sim-observations.mcap"
VERIFY = ROOT / ".github/workflows/verify.yml"
SYSTEM_TEST = "Living-Proof-Labs/livingproof/.github/workflows/system-test.yml"
# First livingproof release whose system-test.yml works for an external caller (PR 308).
SYSTEM_TEST_FLOOR = (4, 8, 3)

EVALUATOR = """
import argparse, json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("manifest", type=Path)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
args.out.parent.mkdir(parents=True, exist_ok=True)
args.out.write_text(json.dumps({"conclusion": "PASS"}), encoding="utf-8")
"""


def _verifier_run(tmp_path: Path, monkeypatch, *, sim: str | None, robot: str | None = "mock"):
    """A real verifier run of the shared fixture's trial and world; returns its run.json."""
    mods = tmp_path / "mods"
    mods.mkdir(exist_ok=True)
    (mods / "syssim_eval.py").write_text(EVALUATOR, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(mods))
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "eval.json").write_text(
        json.dumps(
            {
                "id": "syssim",
                "grading": "robot",
                "entrypoint": {"module": "syssim_eval"},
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
                "trial": {"name": TRIAL, "world": WORLD, "evidence_manifest": "manifest.json"},
                "evaluators": [{"descriptor": "eval.json"}],
            }
        ),
        encoding="utf-8",
    )
    outcome = run_verification(config, tmp_path / "results", robot=robot, sim=sim)
    return outcome.result_path


@pytest.fixture
def sim_run(tmp_path, monkeypatch) -> Path:
    return _verifier_run(tmp_path, monkeypatch, sim="mock")


def _edit(run_json: Path, change) -> None:
    doc = json.loads(run_json.read_text(encoding="utf-8"))
    change(doc)
    run_json.write_text(json.dumps(doc), encoding="utf-8")


def _check(run_json: Path):
    return checker.check_run(run_json, simulator="mock", world_id=WORLD["id"])


def test_a_mock_simulator_run_passes_and_reports_its_evidence(sim_run):
    found = _check(sim_run)
    doc = json.loads(sim_run.read_text(encoding="utf-8"))
    assert found["name"] == "mock"
    assert found["version"] == doc["provenance"]["simulator"]["version"]
    assert found["entry_point"] == doc["provenance"]["simulator"]["entry_point"]
    assert found["path"] == SIM_PATH
    assert found["sha256"] == hashlib.sha256((sim_run.parent / SIM_PATH).read_bytes()).hexdigest()
    assert found["messages"] == 2


def test_a_run_without_sim_fails_the_check(tmp_path, monkeypatch):
    run_json = _verifier_run(tmp_path, monkeypatch, sim=None)
    with pytest.raises(checker.SimEvidenceError, match="no provenance.simulator"):
        _check(run_json)


def test_missing_provenance_simulator_fails(sim_run):
    _edit(sim_run, lambda doc: doc["provenance"].pop("simulator"))
    with pytest.raises(checker.SimEvidenceError, match="no provenance.simulator"):
        _check(sim_run)


def test_another_simulator_name_fails(sim_run):
    _edit(sim_run, lambda doc: doc["provenance"]["simulator"].update(name="other"))
    with pytest.raises(checker.SimEvidenceError, match="name is 'other', expected 'mock'"):
        _check(sim_run)


@pytest.mark.parametrize("key", ["version", "entry_point"])
def test_empty_simulator_version_or_entry_point_fails(sim_run, key):
    _edit(sim_run, lambda doc: doc["provenance"]["simulator"].update({key: ""}))
    with pytest.raises(checker.SimEvidenceError, match=f"simulator.{key} is missing"):
        _check(sim_run)


def test_unlisted_sim_observation_fails(sim_run):
    _edit(
        sim_run,
        lambda doc: doc.update(artifacts=[a for a in doc["artifacts"] if a["path"] != SIM_PATH]),
    )
    with pytest.raises(checker.SimEvidenceError, match=f"no observation artifact at {SIM_PATH}"):
        _check(sim_run)


def test_sim_observation_missing_on_disk_fails(sim_run):
    (sim_run.parent / SIM_PATH).unlink()
    with pytest.raises(checker.SimEvidenceError, match="listed but not on disk"):
        _check(sim_run)


def test_sim_observation_with_a_different_sha256_fails(sim_run):
    path = sim_run.parent / SIM_PATH
    path.write_bytes(path.read_bytes() + b"\0")
    with pytest.raises(checker.SimEvidenceError, match="does not match its listed sha256"):
        _check(sim_run)


def test_sim_observation_without_sim_messages_fails(sim_run):
    # Swap in the robot's MCAP (only /robot/observation messages) and relist its sha256.
    robot = sim_run.parent / f"trials/{TRIAL}/observation/observations.mcap"
    shutil.copyfile(robot, sim_run.parent / SIM_PATH)
    digest = hashlib.sha256(robot.read_bytes()).hexdigest()

    def relist(doc):
        for artifact in doc["artifacts"]:
            if artifact["path"] == SIM_PATH:
                artifact["sha256"] = digest

    _edit(sim_run, relist)
    with pytest.raises(checker.SimEvidenceError, match="has no /sim/observation messages"):
        _check(sim_run)


def test_a_different_world_fails(sim_run):
    with pytest.raises(checker.SimEvidenceError, match="world id 'hallway-open', expected 'x'"):
        checker.check_run(sim_run, simulator="mock", world_id="x")


def test_results_without_any_run_fail(tmp_path):
    with pytest.raises(checker.SimEvidenceError, match="no run.json found"):
        checker.check_results([tmp_path])


def test_results_with_the_wrong_number_of_runs_fail(sim_run):
    with pytest.raises(checker.SimEvidenceError, match="found 1 run.json files, expected 3"):
        checker.check_results([sim_run.parents[2]], expect_runs=3)


def test_main_prints_and_summarises_the_evidence(sim_run, tmp_path, capsys):
    summary = tmp_path / "summary.md"
    code = checker.main(
        [str(sim_run.parents[2]), "--world-id", "hallway-open", "--expect-runs", "1",
         "--summary", str(summary)]
    )  # fmt: skip
    assert code == 0
    found = _check(sim_run)
    for text in (capsys.readouterr().out, summary.read_text(encoding="utf-8")):
        assert "### System test simulator evidence" in text
        for value in ("mock", found["version"], found["entry_point"], SIM_PATH, found["sha256"]):
            assert value in text
        assert "2 `/sim/observation` messages" in text


def test_main_exits_1_naming_what_is_missing(tmp_path, monkeypatch, capsys):
    run_json = _verifier_run(tmp_path, monkeypatch, sim=None)
    assert checker.main([str(run_json.parents[2])]) == 1
    err = capsys.readouterr().err
    assert "System test simulator check failed:" in err
    assert "no provenance.simulator" in err


# --- workflow wiring -------------------------------------------------------------------


def _job(job: str) -> str:
    text = VERIFY.read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(job)}:\s*$", text, re.MULTILINE)
    assert match, f"missing job {job!r}"
    rest = text[match.end() :]
    end = re.search(r"^  \S", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def test_sim_evidence_job_checks_every_system_test_case():
    mock = _job("system-test-mock")
    job = _job("system-test-sim-evidence")
    assert "needs: [system-test-mock]" in job
    assert "if: ${{ !cancelled() && needs.system-test-mock.result != 'skipped' }}" in job
    prefix = re.search(r"^      artifact-prefix: (\S+)$", mock, re.MULTILINE).group(1)
    assert (
        f"pattern: {prefix}-results-*-${{{{ github.run_id }}}}-${{{{ github.run_attempt }}}}" in job
    )
    assert "path: system-test-results" in job
    run = re.search(r"tools/check_system_sim\.py(.*?)system-test-results\n", job, re.DOTALL)
    assert run, "the job does not run tools/check_system_sim.py on the downloaded results"
    args = run.group(1)
    assert "--simulator mock" in args
    assert "--world-id hallway-open" in args
    assert "--expect-runs 3" in args
    assert '--summary "$GITHUB_STEP_SUMMARY"' in args


def test_system_test_is_pinned_to_a_full_sha_at_or_after_the_external_caller_fix():
    mock = _job("system-test-mock")
    (line,) = re.findall(rf"^    uses: {re.escape(SYSTEM_TEST)}@(.+)$", mock, re.MULTILINE)
    ref, _, comment = line.partition(" # ")
    assert re.fullmatch(r"[0-9a-f]{40}", ref), f"system-test.yml is pinned to {ref!r}, not a SHA"
    released = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", comment.strip())
    if released:
        assert tuple(map(int, released.groups())) >= SYSTEM_TEST_FLOOR, comment
    else:
        # Until v4.8.3 is tagged the pin is livingproof main, flagged for a re-pin.
        assert comment.startswith("unreleased livingproof main"), comment
        assert "UNRELEASED PIN" in mock and "Re-pin to the v4.8.3" in mock
