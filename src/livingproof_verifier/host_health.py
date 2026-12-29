# SPDX-License-Identifier: Apache-2.0
"""Record lightweight host/runtime vitals during a verification run (livingproof-verifier#163).

A :class:`HostHealthSampler` takes one sample at the start of the trial, one every
``SAMPLING_INTERVAL_S`` (0.5 s) of wall time while the trial runs, and one at the end.
Each sample holds the host CPU utilization (percent, over the time since the previous
sample), memory utilization (percent), and the used percentage and free bytes of the
filesystem that holds the run output. Metrics come from ``/proc/stat``, ``/proc/meminfo``
and :func:`shutil.disk_usage` (standard library only).

The samples are written to ``observation/host-health.json`` in the format that the
``host-vitals`` adapter of ``livingproof-health`` 1.8.0 reads::

    {
      "format": "livingproof-host-health/1",
      "clock": "mcap-log-time",
      "sampling_interval_s": 0.5,
      "samples": [
        {"time_ns": "0", "phase": "start", "wall_time_ns": "1766450000000000000",
         "cpu_percent": 5.0, "memory_percent": 40.0,
         "disk_percent": 61.0, "disk_free_bytes": 123456789}
      ],
      "errors": [{"time_ns": "...", "reason": "..."}]
    }

Clock: the observation MCAP files (``observation/*.mcap``) stamp ``log_time`` with each
observation's ``time_s`` in nanoseconds, which is simulation or robot time, not the wall
clock. Health snapshots replayed from those files are on that clock, named
``mcap-log-time``. The sampler measures wall time (``time.monotonic_ns``), so after the
trial each sample is placed on the recording clock by linear interpolation between the
start sample (mapped to the first recorded observation time) and the end sample (mapped
to the last recorded observation time). ``time_ns`` is that recording time as a canonical
decimal string, so freshness works against replayed observations. Each sample also keeps
``wall_time_ns``, the Unix wall-clock time (``time.time_ns``) it was taken, as a decimal
string. When the run records no observations, samples keep their Unix wall-clock time and
``clock`` is ``unix-epoch``, which the adapter reports as not aligned (partial, unknown
freshness) instead of pretending alignment.

Bounds and overhead: the periodic interval is 0.5 s of wall time, at most
``MAX_SAMPLES`` (7200, one hour at 0.5 s) periodic samples are kept, and each sample reads
two small ``/proc`` files and calls ``statvfs`` once, which takes well under a
millisecond. Sampling runs on one daemon thread that sleeps between samples and never
blocks the trial. CPU utilization needs two readings, so the start sample's
``cpu_percent`` covers the short span between the sampler's creation and the trial start;
it is omitted when that span has no CPU tick.

Advisory and failure safe: every capture, write and registration failure is caught. A
failed metric is left out of its sample (the adapter reports it as ``unknown``) and named
in ``errors`` by a stable failure category (``cpu_percent unavailable``,
``memory_percent unavailable``, ``disk usage unavailable``, ``<phase> sample failed`` or
``periodic sampling could not start``); exception text is never written. If nothing could be sampled, ``samples`` is empty and ``errors`` says why,
which the adapter reports as ``unknown``, never healthy. Host vitals never change a
Scenario or Run verdict.
"""

from __future__ import annotations

import contextlib
import json
import math
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HOST_HEALTH_FILE = "host-health.json"
HOST_HEALTH_PATH = f"observation/{HOST_HEALTH_FILE}"
HOST_HEALTH_FORMAT = "livingproof-host-health/1"
RECORDING_CLOCK = "mcap-log-time"
WALL_CLOCK = "unix-epoch"

# Periodic samples are taken every 0.5 s of wall time while the trial runs.
SAMPLING_INTERVAL_S = 0.5
# At most this many periodic samples are kept (one hour at the 0.5 s interval).
MAX_SAMPLES = 7200

PHASE_START = "start"
PHASE_PERIODIC = "periodic"
PHASE_END = "end"

# Stable, shareable failure categories written to errors in host-health.json.
# Capture failures record only these fixed strings, never exception text, which could
# disclose local environment details such as paths (livingproof-verifier#163).
CPU_UNAVAILABLE = "cpu_percent unavailable"
MEMORY_UNAVAILABLE = "memory_percent unavailable"
DISK_UNAVAILABLE = "disk usage unavailable"
SAMPLE_FAILED = "failed"
PERIODIC_SAMPLING_NOT_STARTED = "periodic sampling could not start"


def _cpu_times(proc_stat: Path = Path("/proc/stat")) -> tuple[int, int]:
    """Return (idle, total) CPU ticks from the aggregate ``cpu`` line of ``/proc/stat``."""
    with proc_stat.open(encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("cpu "):
                fields = [int(value) for value in line.split()[1:]]
                # idle + iowait count as idle time.
                idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
                return idle, sum(fields)
    raise ValueError("/proc/stat has no aggregate cpu line")


def _memory_percent(proc_meminfo: Path = Path("/proc/meminfo")) -> float:
    """Return used memory as a percentage of MemTotal, using MemAvailable when present."""
    values: dict[str, int] = {}
    with proc_meminfo.open(encoding="utf-8") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable", "MemFree"):
                values[key] = int(rest.split()[0])
    total = values["MemTotal"]
    available = values.get("MemAvailable", values.get("MemFree"))
    if total <= 0 or available is None:
        raise ValueError("/proc/meminfo has no usable memory totals")
    return round(100.0 * (total - available) / total, 2)


def _disk_usage(path: Path) -> tuple[float, int]:
    """Return (used percent, free bytes) of the filesystem holding ``path``.

    The used percentage follows ``df``: used / (used + free), which leaves out blocks
    reserved for root.
    """
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    denominator = usage.used + usage.free
    percent = round(100.0 * usage.used / denominator, 2) if denominator > 0 else 0.0
    return percent, int(usage.free)


def _finite_percent(value: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


@dataclass
class _Sample:
    mono_ns: int
    wall_ns: int
    phase: str
    metrics: dict[str, Any] = field(default_factory=dict)


class HostHealthSampler:
    """Sample host vitals at the start, periodically, and at the end of one trial."""

    def __init__(
        self,
        disk_path: Path | str,
        *,
        interval_s: float = SAMPLING_INTERVAL_S,
        max_samples: int = MAX_SAMPLES,
    ) -> None:
        self.disk_path = Path(disk_path)
        self.interval_s = interval_s
        self.max_samples = max_samples
        self._samples: list[_Sample] = []
        self._errors: list[tuple[int, int, str]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._previous_cpu: tuple[int, int] | None = None
        self._capped = False
        try:
            self._previous_cpu = _cpu_times()
        except Exception:  # noqa: BLE001 - advisory capture never raises
            self._previous_cpu = None

    # -- capture -----------------------------------------------------------------

    def _cpu_percent(self) -> float | None:
        current = _cpu_times()
        previous = self._previous_cpu
        self._previous_cpu = current
        if previous is None:
            return None
        idle = current[0] - previous[0]
        total = current[1] - previous[1]
        if total <= 0:
            return None
        return round(min(100.0, max(0.0, 100.0 * (total - idle) / total)), 2)

    def _take(self, phase: str) -> None:
        sample = _Sample(time.monotonic_ns(), time.time_ns(), phase)
        failures: list[str] = []
        try:
            cpu = self._cpu_percent()
            if cpu is not None:
                sample.metrics["cpu_percent"] = cpu
        except Exception:  # noqa: BLE001
            failures.append(CPU_UNAVAILABLE)
        try:
            memory = _finite_percent(_memory_percent())
            if memory is None:
                raise ValueError("memory_percent is not finite")
            sample.metrics["memory_percent"] = memory
        except Exception:  # noqa: BLE001
            failures.append(MEMORY_UNAVAILABLE)
        try:
            percent, free = _disk_usage(self.disk_path)
            sample.metrics["disk_percent"] = percent
            sample.metrics["disk_free_bytes"] = free
        except Exception:  # noqa: BLE001
            failures.append(DISK_UNAVAILABLE)
        with self._lock:
            self._samples.append(sample)
            for reason in failures:
                self._errors.append((sample.mono_ns, sample.wall_ns, f"{phase} sample: {reason}"))

    def _safe_take(self, phase: str) -> None:
        try:
            self._take(phase)
        except Exception:  # noqa: BLE001 - advisory capture never raises
            with self._lock:
                self._errors.append(
                    (
                        time.monotonic_ns(),
                        time.time_ns(),
                        f"{phase} sample {SAMPLE_FAILED}",
                    )
                )

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            with self._lock:
                periodic = sum(1 for s in self._samples if s.phase == PHASE_PERIODIC)
            if periodic >= self.max_samples:
                if not self._capped:
                    self._capped = True
                    with self._lock:
                        self._errors.append(
                            (
                                time.monotonic_ns(),
                                time.time_ns(),
                                f"periodic sampling stopped at the cap of {self.max_samples} samples",
                            )
                        )
                continue
            self._safe_take(PHASE_PERIODIC)

    def start(self) -> None:
        """Take the start sample and begin periodic sampling. Never raises."""
        self._safe_take(PHASE_START)
        try:
            self._thread = threading.Thread(
                target=self._loop, name="livingproof-host-health", daemon=True
            )
            self._thread.start()
        except Exception:  # noqa: BLE001
            self._thread = None
            with self._lock:
                self._errors.append(
                    (
                        time.monotonic_ns(),
                        time.time_ns(),
                        PERIODIC_SAMPLING_NOT_STARTED,
                    )
                )

    def stop(self) -> None:
        """Stop periodic sampling and take the end sample. Never raises."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            with contextlib.suppress(Exception):
                thread.join(timeout=5.0)
            self._thread = None
        self._safe_take(PHASE_END)

    # -- output ------------------------------------------------------------------

    def document(self, observation_times_ns: list[int] | None) -> dict[str, Any]:
        """Return the ``livingproof-host-health/1`` document for the recorded samples.

        ``observation_times_ns`` are the MCAP ``log_time`` values of the recorded
        observations. When it is non-empty, sample times are mapped onto that
        recording clock; otherwise they stay Unix wall-clock times.
        """
        with self._lock:
            samples = list(self._samples)
            errors = list(self._errors)

        times = sorted(t for t in (observation_times_ns or []) if isinstance(t, int) and t >= 0)
        if times and samples:
            clock = RECORDING_CLOCK
            start_mono = samples[0].mono_ns
            end_mono = samples[-1].mono_ns
            first, last = times[0], times[-1]
            span = end_mono - start_mono

            def place(mono_ns: int) -> int:
                if span <= 0:
                    return first
                fraction = min(1.0, max(0.0, (mono_ns - start_mono) / span))
                return round(first + fraction * (last - first))

            def stamp(mono_ns: int, wall_ns: int) -> int:
                return place(mono_ns)
        else:
            clock = WALL_CLOCK

            def stamp(mono_ns: int, wall_ns: int) -> int:
                return wall_ns

        out_samples = []
        for sample in samples:
            entry: dict[str, Any] = {
                "time_ns": str(stamp(sample.mono_ns, sample.wall_ns)),
                "phase": sample.phase,
                "wall_time_ns": str(sample.wall_ns),
            }
            entry.update(sample.metrics)
            out_samples.append(entry)
        document: dict[str, Any] = {
            "format": HOST_HEALTH_FORMAT,
            "clock": clock,
            "sampling_interval_s": self.interval_s,
            "samples": out_samples,
        }
        out_errors = [
            {"time_ns": str(stamp(mono_ns, wall_ns)), "reason": reason}
            for mono_ns, wall_ns, reason in errors
        ]
        if not out_samples:
            out_errors.append(
                {
                    "time_ns": str(time.time_ns()) if clock == WALL_CLOCK else "0",
                    "reason": "no host vitals samples were recorded",
                }
            )
        if out_errors:
            document["errors"] = out_errors
        return document


def write_document(path: Path, document: dict[str, Any]) -> None:
    """Write ``document`` as JSON to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")
