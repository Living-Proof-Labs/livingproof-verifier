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
PIN_SPEC = importlib.util.spec_from_file_location(
    "check_workflow_pin", ROOT / "tools/check_workflow_pin.py"
)
pin = importlib.util.module_from_spec(PIN_SPEC)
PIN_SPEC.loader.exec_module(pin)

WORLD = {"id": "hallway-open", "version": "0.1.0"}
TRIAL = "livingproof-integration-fixture"
SIM_PATH = "observation/sim-observations.mcap"
VERIFY = ROOT / ".github/workflows/verify.yml"
RELEASE = ROOT / ".github/workflows/release.yml"
PREFIX = "verifier-candidate-results"
# The shared system test's cases and the verdict each one must record.
CASES = {"pass": "PASS", "fail": "FAIL", "advisory": "INCONCLUSIVE"}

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
                "trial": {"name": TRIAL, "world": WORLD},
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
    robot = sim_run.parent / "observation/observations.mcap"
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


def _case_results(sim_run: Path, root: Path, cases: dict[str, str]) -> Path:
    """Lay the run out as the evidence job downloads it: one folder per case's artifact."""
    for case, verdict in cases.items():
        folder = root / f"{PREFIX}-{case}-48251320606-1"
        shutil.copytree(sim_run.parents[2], folder)
        (run_json,) = folder.rglob("run.json")
        _edit(run_json, lambda doc, verdict=verdict: doc.update(verdict=verdict))
    return root


def _cases(root: Path, cases: dict[str, str] = CASES):
    return checker.check_cases([root], prefix=PREFIX, cases=cases, world_id=WORLD["id"])


def test_each_case_maps_to_one_run_with_its_verdict(sim_run, tmp_path):
    found = _cases(_case_results(sim_run, tmp_path / "dl", CASES))
    assert [(item["case"], item["verdict"]) for item in found] == list(CASES.items())
    assert all(item["name"] == "mock" and item["messages"] == 2 for item in found)


def test_a_missing_case_fails(sim_run, tmp_path):
    root = _case_results(sim_run, tmp_path / "dl", {"pass": "PASS", "fail": "FAIL"})
    with pytest.raises(checker.SimEvidenceError, match="case 'advisory': expected one .* found 0"):
        _cases(root)


def test_a_case_with_another_cases_verdict_fails(sim_run, tmp_path):
    root = _case_results(sim_run, tmp_path / "dl", {**CASES, "fail": "PASS"})
    with pytest.raises(checker.SimEvidenceError, match="case 'fail': run recorded 'PASS'"):
        _cases(root)


def test_a_case_with_two_runs_fails(sim_run, tmp_path):
    root = _case_results(sim_run, tmp_path / "dl", CASES)
    folder = root / f"{PREFIX}-advisory-48251320606-1"
    (run_dir,) = (folder / "runs").iterdir()
    shutil.copytree(run_dir, folder / "runs" / "second")
    with pytest.raises(checker.SimEvidenceError, match="case 'advisory': expected one run.json"):
        _cases(root)


def test_an_unexpected_case_fails(sim_run, tmp_path):
    root = _case_results(sim_run, tmp_path / "dl", {**CASES, "extra": "PASS"})
    with pytest.raises(checker.SimEvidenceError, match="unexpected system-test case 'extra'"):
        _cases(root)


def test_a_case_run_without_the_simulator_fails(sim_run, tmp_path):
    root = _case_results(sim_run, tmp_path / "dl", CASES)
    (run_json,) = (root / f"{PREFIX}-fail-48251320606-1").rglob("run.json")
    _edit(run_json, lambda doc: doc["provenance"].pop("simulator"))
    with pytest.raises(checker.SimEvidenceError, match="no provenance.simulator"):
        _cases(root)


def test_main_maps_cases_and_names_them_in_the_summary(sim_run, tmp_path, capsys):
    root = _case_results(sim_run, tmp_path / "dl", CASES)
    args = [str(root), "--world-id", "hallway-open", "--artifact-prefix", PREFIX]
    for case, verdict in CASES.items():
        args += ["--case", f"{case}={verdict}"]
    assert checker.main(args) == 0
    out = capsys.readouterr().out
    for case, verdict in CASES.items():
        assert f"Case `{case}` ({verdict}): Simulator `mock`" in out


def test_main_prints_and_summarises_the_evidence(sim_run, tmp_path, capsys):
    summary = tmp_path / "summary.md"
    code = checker.main(
        [str(sim_run.parents[2]), "--world-id", "hallway-open", "--summary", str(summary)]
    )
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


# --- provenance.image (verifier#64) -----------------------------------------------------

IMAGE_DIGEST = "sha256:" + "5e" * 32
IMAGE_REF = f"ghcr.io/living-proof-labs/livingproof:12.1.0@{IMAGE_DIGEST}"


def _image_run(tmp_path, monkeypatch, ref: str | None) -> Path:
    """A real verifier run inside an image, with or without a digest-pinned ref passed in."""
    monkeypatch.setenv("LIVINGPROOF_IMAGE_VERSION", "12.1.0")
    if ref is None:
        monkeypatch.delenv("LIVINGPROOF_IMAGE_REF", raising=False)
    else:
        monkeypatch.setenv("LIVINGPROOF_IMAGE_REF", ref)
    return _verifier_run(tmp_path, monkeypatch, sim="mock")


@pytest.fixture
def image_run(tmp_path, monkeypatch) -> Path:
    """What the shared system test produces: an image built in the job, so no reference."""
    return _image_run(tmp_path, monkeypatch, None)


@pytest.fixture
def pinned_image_run(tmp_path, monkeypatch) -> Path:
    return _image_run(tmp_path, monkeypatch, IMAGE_REF)


def _check_image(run_json: Path, version: str = "12.1.0"):
    return checker.check_run(
        run_json, simulator="mock", world_id=WORLD["id"], image_version=version
    )


def test_a_run_recording_the_image_version_passes_and_reports_it(image_run):
    assert _check_image(image_run)["image"] == {"version": "12.1.0", "ref": None, "digest": None}


def test_a_run_recording_a_digest_pinned_ref_passes_and_reports_it(pinned_image_run):
    found = _check_image(pinned_image_run)
    assert found["image"] == {"version": "12.1.0", "ref": IMAGE_REF, "digest": IMAGE_DIGEST}


def test_without_image_version_the_image_is_not_checked(sim_run):
    assert _check(sim_run)["image"] is None


def test_a_run_without_provenance_image_fails_the_image_check(sim_run):
    with pytest.raises(checker.SimEvidenceError):
        _check_image(sim_run)


def test_another_image_version_fails(image_run):
    with pytest.raises(checker.SimEvidenceError):
        _check_image(image_run, "12.0.0")


@pytest.mark.parametrize(
    "change",
    [
        lambda image: image.pop("digest"),
        lambda image: image.update(digest="sha256:" + "0" * 64),
        lambda image: image.update(ref="ghcr.io/living-proof-labs/livingproof:12.1.0"),
        lambda image: image.pop("ref"),
    ],
    ids=["ref-without-digest", "other-digest", "ref-not-digest-pinned", "digest-without-ref"],
)
def test_a_ref_and_digest_that_do_not_agree_fail(pinned_image_run, change):
    _edit(pinned_image_run, lambda doc: change(doc["provenance"]["image"]))
    with pytest.raises(checker.SimEvidenceError):
        _check_image(pinned_image_run)


def test_main_checks_every_case_for_the_image_and_summarises_it(image_run, tmp_path, capsys):
    root = _case_results(image_run, tmp_path / "dl", CASES)
    args = [str(root), "--world-id", "hallway-open", "--artifact-prefix", PREFIX]
    for case, verdict in CASES.items():
        args += ["--case", f"{case}={verdict}"]
    summary = tmp_path / "summary.md"
    assert checker.main([*args, "--image-version", "12.1.0", "--summary", str(summary)]) == 0
    for text in (capsys.readouterr().out, summary.read_text(encoding="utf-8")):
        assert text.count("image `12.1.0` (no reference)") == len(CASES)
    (run_json,) = (root / f"{PREFIX}-fail-48251320606-1").rglob("run.json")
    _edit(run_json, lambda doc: doc["provenance"].pop("image"))
    assert checker.main([*args, "--image-version", "12.1.0"]) == 1
    assert checker.main(args) == 0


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
    assert f"--artifact-prefix {prefix}-results" in args
    for case, verdict in CASES.items():
        assert f"--case {case}={verdict}" in args
    assert '--summary "$GITHUB_STEP_SUMMARY"' in args


def test_ci_resolves_the_system_test_pin_against_its_tag():
    verify = _job("verify")
    assert "tools/check_workflow_pin.py --resolve-tags" in verify
    assert "GH_TOKEN: ${{ github.token }}" in verify


def test_release_workflow_grants_what_the_nested_system_test_needs():
    # A reusable workflow's jobs can't ask for more than its caller grants, so Release's
    # call to verify.yml must allow the system-test jobs' `actions: read`.
    assert "actions: read" in _job("system-test-mock")
    text = RELEASE.read_text(encoding="utf-8")
    match = re.search(r"^  verify:\n((?:    .*\n)*)", text, re.MULTILINE)
    assert match and "uses: ./.github/workflows/verify.yml" in match.group(1)
    assert re.search(r"^      actions: read$", match.group(1), re.MULTILINE)


# --- the system-test.yml pin -----------------------------------------------------------

UNRELEASED = "54a434d3bb146ca5f02e3ffbbbb0ab1071de392d"  # livingproof main at PR 308
RELEASED = "eeba94c8e942e598d8068298e3e3aa099e013594"  # livingproof v4.8.3
OTHER = "76ba0f2a9eb5021897765d28b862b12e35627ce3"  # livingproof v4.8.1


def _repin(text: str, ref: str) -> str:
    # Only the first caller: the others keep their own pin.
    line = re.findall(rf"^    uses: {re.escape(pin.SYSTEM_TEST)}@.+$", text, re.MULTILINE)[0]
    return text.replace(line, f"    uses: {pin.SYSTEM_TEST}@{ref}", 1)


@pytest.mark.parametrize(
    ("ref", "problem"),
    [
        ("fix/system-test-composite-action", "not a full SHA"),
        (f"{OTHER} # unreleased livingproof main (PR 308)", "not a recorded unreleased pin"),
        (f"{OTHER} # v4.8.1", "older than v4.8.3"),
    ],
)
def test_a_pin_that_does_not_match_its_comment_fails(ref, problem):
    problems = pin.pin_problems(_repin(VERIFY.read_text(encoding="utf-8"), ref))
    assert any(problem in item for item in problems), problems


def test_an_unreleased_pin_needs_its_recorded_comment_and_re_pin_note(monkeypatch):
    monkeypatch.setattr(pin, "UNRELEASED_PINS", {UNRELEASED: "unreleased livingproof main"})
    text = _repin(VERIFY.read_text(encoding="utf-8"), f"{UNRELEASED} # unreleased livingproof main")
    assert pin.pin_problems(text) == ["an unreleased pin needs the UNRELEASED PIN re-pin note"]
    noted = text.replace(
        f"    uses: {pin.SYSTEM_TEST}@",
        f"    # UNRELEASED PIN: Re-pin to the v4.8.3 release.\n    uses: {pin.SYSTEM_TEST}@",
    )
    assert pin.pin_problems(noted) == []
    wrong = _repin(text, f"{UNRELEASED} # unreleased")
    assert any("must be commented" in item for item in pin.pin_problems(wrong))


def test_a_release_pin_must_be_the_commit_its_tag_resolves_to():
    # A new released tag is accepted without being copied into a local list.
    tag = "v99.0.0"
    sha = RELEASED
    text = f"jobs:\n  mock:\n    uses: {pin.SYSTEM_TEST}@{sha} # {tag}\n"
    assert pin.pin_problems(text, {tag: sha}.__getitem__) == []
    moved = pin.pin_problems(text, {tag: OTHER}.__getitem__)
    assert moved == [f"{tag} is {OTHER}, but system-test.yml is pinned to {sha}"] * len(
        pin.pin_lines(text)
    )
    missing = pin.pin_problems(text, {}.__getitem__)
    assert missing and missing[0].startswith("cannot resolve")


def test_resolving_a_tag_peels_annotated_tags():
    api = "https://api.github.com/repos/Living-Proof-Labs/livingproof/git"
    objects = {
        f"{api}/ref/tags/v4.8.3": {"object": {"type": "tag", "sha": "a" * 40}},
        f"{api}/tags/{'a' * 40}": {"object": {"type": "commit", "sha": UNRELEASED}},
        f"{api}/ref/tags/v4.8.2": {"object": {"type": "commit", "sha": OTHER}},
    }
    assert pin.resolve_tag("v4.8.3", objects.__getitem__) == UNRELEASED
    assert pin.resolve_tag("v4.8.2", objects.__getitem__) == OTHER


def test_every_system_test_caller_is_checked():
    text = VERIFY.read_text(encoding="utf-8")
    assert len(pin.pin_lines(text)) > 1
    (line,) = {
        line
        for line in re.findall(rf"^    uses: {re.escape(pin.SYSTEM_TEST)}@.+$", text, re.MULTILINE)
    }
    # Re-pin only the last caller to a commit its comment does not name.
    last = text.rindex(line)
    drifted = (
        text[:last] + f"    uses: {pin.SYSTEM_TEST}@{OTHER} # v13.0.0" + text[last + len(line) :]
    )
    tags = {comment: sha for sha, comment, _ in pin.pin_lines(text)}
    tags["v13.0.0"] = RELEASED
    assert pin.pin_problems(drifted, tags.__getitem__) == [
        f"v13.0.0 is {RELEASED}, but system-test.yml is pinned to {OTHER}"
    ]


# --- live early-end, video, and evaluator verdict checks (#138) ------------------------


def _make_live_bundle(sim_run: Path, *, delay_s: float = 0.02, role: str = "live-record") -> Path:
    run_dir = sim_run.parent
    trial_path = run_dir / f"evidence-manifest/trials/{TRIAL}/trial.json"
    trial_path.parent.mkdir(parents=True, exist_ok=True)
    trial_bytes = json.dumps(
        {
            "end": "verdict-settled",
            "observations": [
                {"step": 0, "time_s": 0.0, "values": {}},
                {"step": 1, "time_s": round(delay_s, 6), "values": {}},
            ],
        }
    ).encode("utf-8")
    trial_path.write_bytes(trial_bytes)

    live_path = run_dir / "live.json"
    live_bytes = json.dumps(
        {
            "protocol": "livingproof-evaluator-live/1",
            "end_on_settled": True,
            "delivered_ticks": 2,
            "stop_event": {
                "reason": "verdict-settled",
                "evaluator_id": "syssim",
                "check": "hallway-fall",
                "detail": "fell",
                "trigger_tick": 1,
                "effective_tick": 2,
            },
            "evaluators": [
                {
                    "id": "syssim",
                    "live_verdict": "FAIL",
                    "replay_verdict": "FAIL",
                    "agreement": True,
                    "integrity_error": None,
                }
            ],
        }
    ).encode("utf-8")
    live_path.write_bytes(live_bytes)

    video_path = run_dir / f"video/{TRIAL}.webm"
    video_path.parent.mkdir(parents=True, exist_ok=True)
    video_bytes = b"\x1a\x45\xdf\xa3webm"
    video_path.write_bytes(video_bytes)

    def _patch(doc: dict) -> None:
        doc["verdict"] = "FAIL"
        for ev in doc["evaluators"]:
            if ev["id"] == "syssim":
                ev["verdict"] = "FAIL"
        doc["artifacts"] = [
            a
            for a in doc["artifacts"]
            if a.get("path") != f"evidence-manifest/trials/{TRIAL}/trial.json"
        ]
        doc["artifacts"].extend(
            [
                {
                    "path": f"evidence-manifest/trials/{TRIAL}/trial.json",
                    "role": "file",
                    "sha256": hashlib.sha256(trial_bytes).hexdigest(),
                },
                {
                    "path": "live.json",
                    "role": role,
                    "sha256": hashlib.sha256(live_bytes).hexdigest(),
                },
                {
                    "path": f"video/{TRIAL}.webm",
                    "role": "video",
                    "sha256": hashlib.sha256(video_bytes).hexdigest(),
                },
            ]
        )

    _edit(sim_run, _patch)
    return sim_run


def test_live_early_end_video_and_evaluator_checks_pass(sim_run):
    _make_live_bundle(sim_run, delay_s=0.04)
    found = checker.check_run(
        sim_run,
        simulator="mock",
        world_id=WORLD["id"],
        expect_end="verdict-settled",
        expect_verdict="FAIL",
        expect_live_delay_s=1.0,
        expect_live_check="hallway-fall",
        expect_video=True,
        expect_evaluators={"syssim": "FAIL"},
    )
    assert found["live_early_end"]["delay_s"] == pytest.approx(0.04)
    assert found["video"]["bytes"] > 0
    assert found["evaluators"] == {"syssim": "FAIL"}
    line = checker.summary_line(found)
    assert "hallway-fall" in line
    assert f"video/{TRIAL}.webm" in line


def test_live_early_end_rejects_legacy_role_delay_disagreement_and_missing_video(sim_run):
    _make_live_bundle(sim_run, delay_s=0.04, role="x-live-record")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(sim_run, simulator="mock", expect_live_delay_s=1.0)

    _make_live_bundle(sim_run, delay_s=1.5, role="live-record")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(sim_run, simulator="mock", expect_live_delay_s=1.0)

    _make_live_bundle(sim_run, delay_s=0.04, role="live-record")
    (sim_run.parent / f"video/{TRIAL}.webm").write_bytes(b"")
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(sim_run, simulator="mock", expect_video=True)

    _make_live_bundle(sim_run, delay_s=0.04, role="live-record")
    live_path = sim_run.parent / "live.json"
    live_doc = json.loads(live_path.read_text(encoding="utf-8"))
    live_doc["evaluators"][0]["agreement"] = False
    raw = json.dumps(live_doc).encode("utf-8")
    live_path.write_bytes(raw)
    _edit(
        sim_run,
        lambda d: [
            a.__setitem__("sha256", hashlib.sha256(raw).hexdigest())
            for a in d["artifacts"]
            if a.get("path") == "live.json"
        ],
    )
    with pytest.raises(checker.SimEvidenceError):
        checker.check_run(sim_run, simulator="mock", expect_live_delay_s=1.0)
