# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the mock system-test assertion helper and Renovate runtime-image pin."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from mcap.writer import Writer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.system_test.checks import verify_installed_version, verify_run_result


def _write_mcap(path: Path, *, messages: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        writer = Writer(handle)
        writer.start()
        schema_id = writer.register_schema(
            name="livingproof.RobotObservation",
            encoding="jsonschema",
            data=b'{"type": "object"}',
        )
        channel_id = writer.register_channel(
            topic="/robot/observation",
            message_encoding="json",
            schema_id=schema_id,
        )
        for index in range(messages):
            writer.add_message(
                channel_id=channel_id,
                log_time=index + 1,
                publish_time=index + 1,
                data=b'{"time_s": 0.0, "values": {}}',
            )
        writer.finish()


def _make_synthetic_run(
    tmp_path: Path,
    *,
    version: str = "11.2.1.dev1",
    verdict: str = "PASS",
    evaluator_id: str = "mock-evaluator-pass",
    evaluator_verdict: str = "PASS",
    write_eval_file: bool = True,
    include_observation: bool = True,
    mcap_messages: int = 1,
) -> tuple[Path, Path]:
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)

    eval_rel = f"evaluators/{evaluator_id}/mock-system-test.json"
    if write_eval_file:
        eval_path = run_dir / eval_rel
        eval_path.parent.mkdir(parents=True, exist_ok=True)
        eval_path.write_text('{"verdict": "PASS"}\n', encoding="utf-8")

    artifacts: list[dict[str, str]] = [
        {"id": "eval-1", "role": "evaluator-result", "path": eval_rel},
    ]
    if include_observation:
        obs_rel = "trials/mock-system-test/observation/observations.mcap"
        _write_mcap(run_dir / obs_rel, messages=mcap_messages)
        artifacts.append({"id": "obs-1", "role": "observation", "path": obs_rel})

    doc = {
        "format": "livingproof-run-result/2.0.0",
        "id": "01a2555f-89b2-7eba-a5c1-7d7107fcac9b",
        "trial": "mock-system-test",
        "verdict": verdict,
        "provenance": {"verifier_version": version},
        "evaluators": [
            {
                "id": evaluator_id,
                "verdict": evaluator_verdict,
                "artifacts": ["eval-1"],
            }
        ],
        "artifacts": artifacts,
    }
    run_json = run_dir / "run.json"
    run_json.write_text(json.dumps(doc), encoding="utf-8")

    result_file = tmp_path / "result.env"
    result_file.write_text(
        f"run_json={run_json}\nrun_id={doc['id']}\nverdict={verdict}\n",
        encoding="utf-8",
    )
    return run_dir, result_file


def test_verify_installed_version_accepts_matching_and_rejects_mismatch():
    verify_installed_version(
        "11.2.1.dev1",
        installed_version="11.2.1.dev1",
        cli_output="livingproof-verifier, version 11.2.1.dev1",
    )
    with pytest.raises(AssertionError, match="does not match built wheel version"):
        verify_installed_version(
            "11.2.1.dev1",
            installed_version="11.2.0",
            cli_output="livingproof-verifier, version 11.2.1.dev1",
        )
    with pytest.raises(AssertionError, match="does not contain"):
        verify_installed_version(
            "11.2.1.dev1",
            installed_version="11.2.1.dev1",
            cli_output="livingproof-verifier, version 11.2.0",
        )


def test_verify_run_result_passes_on_valid_mock_run(tmp_path):
    run_dir, result_file = _make_synthetic_run(tmp_path)
    doc = verify_run_result(run_dir, "11.2.1.dev1", result_file=result_file)
    assert doc["verdict"] == "PASS"


@pytest.mark.parametrize(
    ("kwargs", "expected_error"),
    [
        ({"verdict": "FAIL"}, "verdict"),
        ({"verdict": "INCONCLUSIVE"}, "verdict"),
        ({"version": "11.2.0"}, "provenance.verifier_version"),
        ({"evaluator_id": "mock-evaluator-fail"}, "mock-evaluator-pass"),
        ({"evaluator_verdict": "FAIL"}, "evaluator 'mock-evaluator-pass' verdict"),
        ({"write_eval_file": False}, "result artifact missing"),
        ({"include_observation": False}, "observation artifact"),
        ({"mcap_messages": 0}, "at least 1 MCAP observation message"),
    ],
)
def test_verify_run_result_rejects_broken_runs(tmp_path, kwargs, expected_error):
    run_dir, result_file = _make_synthetic_run(tmp_path, **kwargs)
    with pytest.raises(AssertionError, match=expected_error):
        verify_run_result(run_dir, "11.2.1.dev1", result_file=result_file)


def test_renovate_runtime_image_regex_matches_taskfile():
    renovate = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    managers = renovate.get("customManagers", [])
    assert len(managers) == 1
    pattern = re.sub(
        r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>",
        r"(?P<\1>",
        managers[0]["matchStrings"][0],
    )
    taskfile_text = (ROOT / "Taskfile.yml").read_text(encoding="utf-8")
    match = re.search(pattern, taskfile_text, re.MULTILINE)
    assert match is not None, "renovate.json customManagers regex did not match Taskfile.yml"
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", match.group("currentValue"))
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", match.group("currentDigest"))
