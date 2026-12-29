# SPDX-License-Identifier: Apache-2.0
"""Host/runtime vitals recorded to observation/host-health.json (livingproof-verifier#163)."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest
from livingproof_results import assert_conforms, verify_run
from mcap.reader import make_reader

from livingproof_verifier import host_health
from livingproof_verifier import runner as verifier_runner
from livingproof_verifier.host_health import HostHealthSampler
from livingproof_verifier.runner import run_verification
from test_closed_loop import SIM_PATH, _config

HOST_PATH = "observation/host-health.json"
DECIMAL = re.compile(r"0|[1-9][0-9]*")

pytest_plugins = ["test_closed_loop"]


def _run(ws, robot, sim, **trial):
    return run_verification(_config(ws, **trial), ws["out"], robot=robot, sim=sim)


def _slow_trial(monkeypatch, seconds: float) -> None:
    """Make the trial take ``seconds`` of wall time so periodic samples are taken."""
    original = verifier_runner._run_trial

    def slow(*args, **kwargs):
        time.sleep(seconds)
        return original(*args, **kwargs)

    monkeypatch.setattr(verifier_runner, "_run_trial", slow)


def _host_doc(run_json: Path) -> dict:
    return json.loads((run_json.parent / HOST_PATH).read_text(encoding="utf-8"))


def _log_times(path: Path) -> list[int]:
    with path.open("rb") as handle:
        return [message.log_time for _s, _c, message in make_reader(handle).iter_messages()]


def _assert_listed(run_json: Path) -> None:
    run = run_json.parent
    result = json.loads(run_json.read_text(encoding="utf-8"))
    (artifact,) = [a for a in result["artifacts"] if a["path"] == HOST_PATH]
    assert artifact["role"] == "file"
    assert artifact["title"] and artifact["description"]
    manifest = json.loads((run / "evidence-manifest/manifest.json").read_text(encoding="utf-8"))
    assert manifest["host_health"] == {"path": HOST_PATH}
    verify_run(run)
    assert_conforms(run_json.parent.parent.parent)


def _assert_schema(doc: dict) -> None:
    assert doc["format"] == "livingproof-host-health/1"
    assert doc["clock"] in {"mcap-log-time", "unix-epoch"}
    assert doc["sampling_interval_s"] == host_health.SAMPLING_INTERVAL_S == 0.5
    for sample in doc["samples"]:
        assert DECIMAL.fullmatch(sample["time_ns"])
        assert DECIMAL.fullmatch(sample["wall_time_ns"])
        assert sample["phase"] in {"start", "periodic", "end"}
        for key in ("cpu_percent", "memory_percent", "disk_percent"):
            if key in sample:
                assert 0.0 <= sample[key] <= 100.0
        if "disk_free_bytes" in sample:
            assert type(sample["disk_free_bytes"]) is int and sample["disk_free_bytes"] >= 0
    times = [int(s["time_ns"]) for s in doc["samples"]]
    assert times == sorted(times)


# --- normal capture -------------------------------------------------------------------------


def test_closed_loop_run_records_start_periodic_and_end_samples(
    workspace,
    plugins,
    monkeypatch,
):
    _slow_trial(monkeypatch, 1.3)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    run_json = outcome.result_path
    doc = _host_doc(run_json)
    _assert_schema(doc)
    phases = [s["phase"] for s in doc["samples"]]
    assert phases[0] == "start" and phases[-1] == "end"
    assert phases.count("periodic") >= 2
    assert set(phases[1:-1]) == {"periodic"}
    assert "errors" not in doc
    for sample in doc["samples"]:
        assert {"memory_percent", "disk_percent", "disk_free_bytes"} <= set(sample)
    assert "cpu_percent" in doc["samples"][-1]
    _assert_listed(run_json)


def test_open_loop_run_records_host_health(workspace, plugins):
    outcome = _run(workspace, None, "open")
    doc = _host_doc(outcome.result_path)
    _assert_schema(doc)
    assert doc["samples"][0]["phase"] == "start"
    assert doc["samples"][-1]["phase"] == "end"
    _assert_listed(outcome.result_path)


def test_sample_times_are_on_the_mcap_log_time_clock(workspace, plugins, monkeypatch):
    _slow_trial(monkeypatch, 1.2)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    doc = _host_doc(outcome.result_path)
    assert doc["clock"] == "mcap-log-time"
    log_times = _log_times(outcome.result_path.parent / SIM_PATH)
    assert doc["samples"][0]["time_ns"] == str(min(log_times))
    assert doc["samples"][-1]["time_ns"] == str(max(log_times))
    assert max(log_times) > 0


def test_run_without_observations_keeps_unix_wall_clock(workspace, plugins):
    outcome = _run(workspace, None, None)
    doc = _host_doc(outcome.result_path)
    assert doc["clock"] == "unix-epoch"
    assert doc["samples"][0]["time_ns"] == doc["samples"][0]["wall_time_ns"]


def test_host_health_does_not_change_the_verdict(workspace, plugins, monkeypatch):
    baseline = _run(workspace, "ctl", "loop", duration_s=1.0)

    def broken(*args, **kwargs):
        raise OSError("metrics unavailable")

    monkeypatch.setattr(host_health, "_cpu_times", broken)
    monkeypatch.setattr(host_health, "_memory_percent", broken)
    monkeypatch.setattr(host_health, "_disk_usage", broken)
    degraded = _run(workspace, "ctl", "loop", duration_s=1.0)
    assert degraded.verdict == baseline.verdict
    assert degraded.result["trial"].get("outcome") == baseline.result["trial"].get("outcome")


# --- bounded sampling ------------------------------------------------------------------------


def test_periodic_sampling_is_bounded_by_the_interval_and_the_cap(tmp_path):
    sampler = HostHealthSampler(tmp_path, interval_s=0.05, max_samples=3)
    sampler.start()
    time.sleep(0.6)
    sampler.stop()
    doc = sampler.document([0, 1_000_000_000])
    phases = [s["phase"] for s in doc["samples"]]
    assert phases[0] == "start" and phases[-1] == "end"
    assert phases.count("periodic") == 3
    assert any("cap of 3" in e["reason"] for e in doc["errors"])


def test_default_bounds_are_documented():
    assert host_health.SAMPLING_INTERVAL_S == 0.5
    assert host_health.MAX_SAMPLES == 7200
    assert "0.5 s" in host_health.__doc__


def test_sampling_overhead_is_small(tmp_path):
    sampler = HostHealthSampler(tmp_path)
    started = time.perf_counter()
    for _ in range(20):
        sampler._safe_take("periodic")
    elapsed = time.perf_counter() - started
    assert elapsed / 20 < 0.05


# --- capture failure path --------------------------------------------------------------------


def test_unreadable_metrics_are_recorded_as_errors_and_the_run_completes(
    workspace,
    plugins,
    monkeypatch,
):
    def broken(*args, **kwargs):
        raise OSError("metrics unavailable")

    monkeypatch.setattr(host_health, "_cpu_times", broken)
    monkeypatch.setattr(host_health, "_memory_percent", broken)
    monkeypatch.setattr(host_health, "_disk_usage", broken)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    doc = _host_doc(outcome.result_path)
    assert doc["samples"], doc
    for sample in doc["samples"]:
        assert not {"cpu_percent", "memory_percent", "disk_percent", "disk_free_bytes"} & set(
            sample
        )
    reasons = " ".join(e["reason"] for e in doc["errors"])
    assert "cpu_percent unavailable" in reasons
    assert "memory_percent unavailable" in reasons
    assert "disk usage unavailable" in reasons
    for error in doc["errors"]:
        assert DECIMAL.fullmatch(error["time_ns"])
    _assert_listed(outcome.result_path)


def test_partial_metric_failure_keeps_the_other_metrics(workspace, plugins, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("meminfo unavailable")

    monkeypatch.setattr(host_health, "_memory_percent", broken)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    doc = _host_doc(outcome.result_path)
    assert all("memory_percent" not in s for s in doc["samples"])
    assert all("disk_percent" in s for s in doc["samples"])
    assert any("memory_percent unavailable" in e["reason"] for e in doc["errors"])


def test_sampler_that_cannot_start_never_fails_the_run(workspace, plugins, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("sampler exploded")

    monkeypatch.setattr(verifier_runner, "HostHealthSampler", broken)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    run = outcome.result_path.parent
    assert not (run / HOST_PATH).exists()
    manifest = json.loads((run / "evidence-manifest/manifest.json").read_text(encoding="utf-8"))
    assert "host_health" not in manifest
    verify_run(run)


def test_unwritable_host_health_never_fails_the_run(workspace, plugins, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(verifier_runner, "write_document", broken)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    run = outcome.result_path.parent
    assert not (run / HOST_PATH).exists()
    manifest = json.loads((run / "evidence-manifest/manifest.json").read_text(encoding="utf-8"))
    assert "host_health" not in manifest
    verify_run(run)


def test_document_without_samples_says_so(tmp_path):
    sampler = HostHealthSampler(tmp_path)
    doc = sampler.document([0])
    assert doc["samples"] == []
    assert doc["errors"][0]["reason"] == "no host vitals samples were recorded"


# --- privacy: stable failure categories, no exception text (Keel follow-up on #163) ----------

SYNTHETIC_MARKER = "SYNTHETIC_HOST_PATH_/private/secret-marker-42"


def _raise_marker(*args, **kwargs):
    raise OSError(SYNTHETIC_MARKER)


def _retained_host_health(run_json: Path) -> tuple[bytes, dict]:
    raw = (run_json.parent / HOST_PATH).read_bytes()
    return raw, json.loads(raw.decode("utf-8"))


def _assert_marker_absent(raw: bytes) -> None:
    assert SYNTHETIC_MARKER.encode("utf-8") not in raw
    assert b"SYNTHETIC_HOST_PATH_" not in raw
    assert b"secret-marker-42" not in raw
    assert b"OSError" not in raw


def _baseline(workspace, plugins):
    return _run(workspace, "ctl", "loop", duration_s=1.0)


def _assert_same_verdict(outcome, baseline) -> None:
    assert outcome.verdict == baseline.verdict
    assert outcome.result["trial"].get("outcome") == baseline.result["trial"].get("outcome")


@pytest.mark.parametrize(
    ("target", "missing", "kept", "category"),
    [
        (
            "_cpu_times",
            {"cpu_percent"},
            {"memory_percent", "disk_percent", "disk_free_bytes"},
            "cpu_percent unavailable",
        ),
        (
            "_memory_percent",
            {"memory_percent"},
            {"cpu_percent", "disk_percent", "disk_free_bytes"},
            "memory_percent unavailable",
        ),
        (
            "_disk_usage",
            {"disk_percent", "disk_free_bytes"},
            {"cpu_percent", "memory_percent"},
            "disk usage unavailable",
        ),
    ],
)
def test_metric_capture_failure_records_only_a_stable_category(
    workspace,
    plugins,
    monkeypatch,
    target,
    missing,
    kept,
    category,
):
    baseline = _baseline(workspace, plugins)
    monkeypatch.setattr(host_health, target, _raise_marker)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    raw, doc = _retained_host_health(outcome.result_path)
    _assert_marker_absent(raw)
    _assert_schema(doc)
    assert doc["samples"]
    for sample in doc["samples"]:
        assert not missing & set(sample)
    later = [s for s in doc["samples"] if s["phase"] != "start"]
    assert later
    for sample in later:
        assert kept <= set(sample)
    reasons = [e["reason"] for e in doc["errors"]]
    assert reasons
    phases = {"start", "periodic", "end"}
    assert all(
        reason.split(" sample: ", 1)[0] in phases and reason.split(" sample: ", 1)[1] == category
        for reason in reasons
    ), reasons
    for error in doc["errors"]:
        assert DECIMAL.fullmatch(error["time_ns"])
    _assert_same_verdict(outcome, baseline)
    _assert_listed(outcome.result_path)


def test_outer_sample_failure_records_only_a_stable_category(workspace, plugins, monkeypatch):
    baseline = _baseline(workspace, plugins)
    monkeypatch.setattr(HostHealthSampler, "_take", _raise_marker)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    raw, doc = _retained_host_health(outcome.result_path)
    _assert_marker_absent(raw)
    _assert_schema(doc)
    assert doc["samples"] == []
    reasons = [e["reason"] for e in doc["errors"]]
    assert "start sample failed" in reasons
    assert "end sample failed" in reasons
    assert set(reasons) <= {
        "start sample failed",
        "periodic sample failed",
        "end sample failed",
        "no host vitals samples were recorded",
    }, reasons
    _assert_same_verdict(outcome, baseline)
    _assert_listed(outcome.result_path)


def test_periodic_thread_start_failure_records_only_a_stable_category(
    workspace,
    plugins,
    monkeypatch,
):
    baseline = _baseline(workspace, plugins)
    original_start = threading.Thread.start

    def start(self, *args, **kwargs):
        if self.name == "livingproof-host-health":
            raise RuntimeError(SYNTHETIC_MARKER)
        return original_start(self, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "start", start)
    outcome = _run(workspace, "ctl", "loop", duration_s=1.0)
    raw, doc = _retained_host_health(outcome.result_path)
    _assert_marker_absent(raw)
    assert b"RuntimeError" not in raw
    _assert_schema(doc)
    phases = [s["phase"] for s in doc["samples"]]
    assert phases[0] == "start" and phases[-1] == "end"
    assert "periodic" not in phases
    for sample in doc["samples"]:
        assert {"memory_percent", "disk_percent", "disk_free_bytes"} <= set(sample)
    assert [e["reason"] for e in doc["errors"]] == ["periodic sampling could not start"]
    _assert_same_verdict(outcome, baseline)
    _assert_listed(outcome.result_path)
