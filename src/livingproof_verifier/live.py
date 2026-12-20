# SPDX-License-Identifier: Apache-2.0
"""Asynchronous live evaluator streaming protocol, early-end polling, and live-vs-replay checks.

Implements ``livingproof-evaluator-live/1`` over stdin/stdout JSON Lines across the evaluator
process boundary. Control ticks are handed to each live evaluator via an unbounded non-blocking
queue so a slow or stalled monitor never delays the control loop. Settled ``FAIL`` verdicts from
``can_end_trial`` evaluators are polled without blocking on later control ticks, recording
``trigger_tick`` (the tick whose sample settled the finding) separately from ``effective_tick``
(the tick where the stop took effect).
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LIVE_PROTOCOL = "livingproof-evaluator-live/1"
VERDICT_SETTLED_END = "verdict-settled"
LIVE_RECORD_FILE = "live.json"
try:
    from livingproof_results import ROLE_LIVE_RECORD
except ImportError:  # pragma: no cover - legacy --no-deps image without live evaluators
    ROLE_LIVE_RECORD = "live-record"
NONDETERMINISM_REASON = "evaluator-nondeterminism"
DEFAULT_LIVE_FINISH_TIMEOUT_S = 30.0
_MAX_STDERR_CHARS = 16_384


@dataclass(frozen=True)
class LiveConfig:
    """Validated ``live`` section of an evaluator implementation descriptor."""

    protocol: str
    arguments: list[Any]
    can_end_trial: bool = False


@dataclass(frozen=True)
class SettledEvent:
    """The final ``settled`` message reported by a live evaluator."""

    tick: int
    verdict: str
    check: str
    detail: str

    def to_record(self) -> dict[str, Any]:
        return {
            "tick": self.tick,
            "verdict": self.verdict,
            "check": self.check,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class StopEvent:
    """An early trial end triggered by a ``can_end_trial`` live evaluator's settled ``FAIL``."""

    reason: str
    evaluator_id: str
    check: str
    detail: str
    trigger_tick: int
    effective_tick: int

    def to_record(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "evaluator_id": self.evaluator_id,
            "check": self.check,
            "detail": self.detail,
            "trigger_tick": self.trigger_tick,
            "effective_tick": self.effective_tick,
        }


@dataclass(frozen=True)
class LiveFinishedEvaluator:
    """Outputs and trace collected from one live evaluator after ``end``."""

    eval_id: str
    can_end_trial: bool
    delivered_ticks: int
    highest_processed_tick: int
    trigger_tick: int | None
    effective_tick: int | None
    settled: SettledEvent | None
    messages: list[dict[str, Any]]
    work_dir: Path
    result_file: Path
    result_subdir: Path


@dataclass(frozen=True)
class LiveComparison:
    """Result of comparing a live evaluator's run against its offline replay."""

    agreement: bool
    verdict_for_fold: str
    integrity_error: dict[str, str] | None
    record_entry: dict[str, Any]


def validate_live_spec(
    spec: dict[str, Any],
    *,
    eval_id: str,
    grading: str,
    error_cls: type[Exception],
) -> LiveConfig | None:
    """Validate an optional ``live`` object on an evaluator descriptor."""
    raw = spec.get("live")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise error_cls(f"Evaluator '{eval_id}' field 'live' must be a JSON object.")
    protocol = raw.get("protocol")
    if protocol != LIVE_PROTOCOL:
        raise error_cls(
            f"Evaluator '{eval_id}' live.protocol must be {LIVE_PROTOCOL!r}; got {protocol!r}."
        )
    arguments = raw.get("arguments")
    if not isinstance(arguments, list):
        raise error_cls(f"Evaluator '{eval_id}' live.arguments must be a list.")
    can_end_trial = raw.get("can_end_trial", False)
    if not isinstance(can_end_trial, bool):
        raise error_cls(f"Evaluator '{eval_id}' live.can_end_trial must be a boolean.")
    if can_end_trial and grading != "robot":
        raise error_cls(
            f"Evaluator '{eval_id}' cannot set live.can_end_trial=true with grading={grading!r}; "
            "only grading='robot' evaluators may end a trial."
        )
    return LiveConfig(protocol=protocol, arguments=arguments, can_end_trial=can_end_trial)


def wire_end_reason(trial_end: str) -> str:
    """Translate the trial file's ``end`` word into the live wire ``end.reason`` vocabulary."""
    if trial_end == "time_limit":
        return "time-limit"
    return trial_end


def _parse_live_message(line: str) -> dict[str, Any]:
    """Parse and validate one JSON Lines reply from a live evaluator's stdout."""
    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed JSON reply: {exc}") from exc
    if not isinstance(msg, dict):
        raise TypeError(f"reply must be a JSON object, got {type(msg).__name__}")
    msg_type = msg.get("type")
    tick = msg.get("tick")
    if not isinstance(tick, int) or isinstance(tick, bool) or tick < 1:
        raise ValueError(f"reply 'tick' must be a positive integer, got {tick!r}")
    if msg_type == "status":
        state = msg.get("state")
        if state != "open":
            raise ValueError(f"status reply 'state' must be 'open', got {state!r}")
        return {"type": "status", "tick": tick, "state": "open"}
    if msg_type == "settled":
        verdict = msg.get("verdict")
        if verdict not in ("FAIL", "PASS"):
            raise ValueError(f"settled reply 'verdict' must be 'FAIL' or 'PASS', got {verdict!r}")
        check = msg.get("check")
        if not isinstance(check, str) or not check.strip():
            raise ValueError(f"settled reply 'check' must be a non-empty string, got {check!r}")
        detail = msg.get("detail", "")
        if not isinstance(detail, str):
            raise ValueError(f"settled reply 'detail' must be a string, got {detail!r}")
        return {
            "type": "settled",
            "tick": tick,
            "verdict": verdict,
            "check": check,
            "detail": detail,
        }
    raise ValueError(f"unknown live reply type {msg_type!r}")


class LiveEvaluatorProcess:
    """One live evaluator subprocess communicating asynchronously over JSON Lines."""

    def __init__(
        self,
        *,
        eval_id: str,
        module: str,
        cmd_args: list[str],
        exit_codes: dict[str, Any],
        can_end_trial: bool,
        work_dir: Path,
        result_file: Path,
        result_subdir: Path,
        error_cls: type[Exception],
    ) -> None:
        self.eval_id = eval_id
        self.module = module
        self.exit_codes = exit_codes
        self.can_end_trial = can_end_trial
        self.work_dir = work_dir
        self.result_file = result_file
        self.result_subdir = result_subdir
        self._error_cls = error_cls

        self._queue: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._messages: list[dict[str, Any]] = []
        self._highest_processed_tick = 0
        self._settled: SettledEvent | None = None
        self._effective_tick: int | None = None
        self._protocol_error: str | None = None
        self._stderr_chunks: list[str] = []
        self._stderr_len = 0
        self._closed = False

        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-m", module, *cmd_args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise error_cls(
                f"Failed to launch live evaluator '{eval_id}' ({module}): {exc}"
            ) from exc

        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name=f"live-writer-{eval_id}",
            daemon=True,
        )
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name=f"live-reader-{eval_id}",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            name=f"live-stderr-{eval_id}",
            daemon=True,
        )
        self._writer_thread.start()
        self._reader_thread.start()
        self._stderr_thread.start()

    def _writer_loop(self) -> None:
        stdin = self._proc.stdin
        if stdin is None:
            return
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                line = json.dumps(item, allow_nan=False) + "\n"
                stdin.write(line)
                stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    def _reader_loop(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            return
        try:
            for raw_line in stdout:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    msg = _parse_live_message(stripped)
                except (ValueError, TypeError) as exc:
                    with self._lock:
                        if self._protocol_error is None:
                            self._protocol_error = str(exc)
                    continue
                with self._lock:
                    if msg["type"] == "status" and self._settled is not None:
                        if self._protocol_error is None:
                            self._protocol_error = (
                                f"evaluator un-settled on tick {msg['tick']} after settling "
                                f"on tick {self._settled.tick}"
                            )
                        continue
                    if msg["type"] == "settled" and self._settled is not None:
                        if self._protocol_error is None:
                            self._protocol_error = (
                                f"evaluator sent a second settled message on tick {msg['tick']} "
                                f"after settling on tick {self._settled.tick}"
                            )
                        continue
                    self._messages.append(msg)
                    self._highest_processed_tick = max(self._highest_processed_tick, msg["tick"])
                    if msg["type"] == "settled":
                        self._settled = SettledEvent(
                            tick=msg["tick"],
                            verdict=msg["verdict"],
                            check=msg["check"],
                            detail=msg["detail"],
                        )
        except OSError:
            pass
        finally:
            try:
                stdout.close()
            except OSError:
                pass

    def _stderr_loop(self) -> None:
        stderr = self._proc.stderr
        if stderr is None:
            return
        try:
            for chunk in stderr:
                if self._stderr_len < _MAX_STDERR_CHARS:
                    remaining = _MAX_STDERR_CHARS - self._stderr_len
                    piece = chunk[:remaining]
                    self._stderr_chunks.append(piece)
                    self._stderr_len += len(piece)
        except OSError:
            pass
        finally:
            try:
                stderr.close()
            except OSError:
                pass

    def send(self, message: dict[str, Any]) -> None:
        """Enqueue one wire message without blocking the caller."""
        self._queue.put(message)

    def settled_fail(self) -> SettledEvent | None:
        """Return the settled ``FAIL`` event if one has arrived, else ``None`` (non-blocking)."""
        with self._lock:
            if self._settled is not None and self._settled.verdict == "FAIL":
                return self._settled
            return None

    def mark_effective_tick(self, tick: int) -> None:
        with self._lock:
            if self._effective_tick is None:
                self._effective_tick = tick

    def abort(self) -> None:
        """Terminate the subprocess and drain threads cleanly on an error path."""
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        if self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2.0)
            except OSError:
                pass
        for thread in (self._writer_thread, self._reader_thread, self._stderr_thread):
            thread.join(timeout=1.0)

    def finish(
        self,
        *,
        end_reason: str,
        delivered_ticks: int,
        deadline: float,
    ) -> LiveFinishedEvaluator:
        """Send ``end``, wait up to ``deadline``, and return the collected live trace."""
        self._queue.put({"type": "end", "reason": end_reason, "tick": delivered_ticks})
        self._queue.put(None)
        remaining = max(0.01, deadline - time.monotonic())
        try:
            returncode = self._proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            self.abort()
            raise self._error_cls(
                f"Live evaluator '{self.eval_id}' did not finish within timeout after trial end."
            ) from exc

        self._closed = True
        for thread in (self._writer_thread, self._reader_thread, self._stderr_thread):
            thread.join(timeout=2.0)

        stderr_text = "".join(self._stderr_chunks).strip()
        suffix = f": {stderr_text}" if stderr_text else ""

        with self._lock:
            protocol_error = self._protocol_error
            messages = list(self._messages)
            highest = self._highest_processed_tick
            settled = self._settled
            effective_tick = self._effective_tick

        if protocol_error is not None:
            raise self._error_cls(
                f"Live evaluator '{self.eval_id}' violated {LIVE_PROTOCOL}: {protocol_error}"
            )

        exit_meaning = self.exit_codes.get(str(returncode))
        if exit_meaning != "result":
            if exit_meaning == "refused":
                raise self._error_cls(
                    f"Live evaluator '{self.eval_id}' refused inputs (exit {returncode}){suffix}"
                )
            raise self._error_cls(
                f"Live evaluator '{self.eval_id}' failed to execute (exit {returncode}){suffix}"
            )

        return LiveFinishedEvaluator(
            eval_id=self.eval_id,
            can_end_trial=self.can_end_trial,
            delivered_ticks=delivered_ticks,
            highest_processed_tick=highest,
            trigger_tick=settled.tick if settled is not None else None,
            effective_tick=effective_tick,
            settled=settled,
            messages=messages,
            work_dir=self.work_dir,
            result_file=self.result_file,
            result_subdir=self.result_subdir,
        )


class LiveSession:
    """Coordinate all live evaluators attached to one closed-loop trial."""

    def __init__(
        self,
        processes: list[LiveEvaluatorProcess],
        *,
        end_on_settled: bool = True,
    ) -> None:
        self._processes = processes
        self.end_on_settled = end_on_settled
        self.delivered_ticks = 0
        self.stop_event: StopEvent | None = None

    def start(self, begin_payload: dict[str, Any]) -> None:
        msg = {"type": "begin", "protocol": LIVE_PROTOCOL, **begin_payload}
        for proc in self._processes:
            proc.send(msg)

    def enqueue_step(self, tick: int, time_s: float, values: dict[str, Any]) -> None:
        """Hand one control period's observation to every live evaluator without blocking."""
        msg = {"type": "step", "tick": tick, "time_s": time_s, "values": values}
        self.delivered_ticks = tick
        for proc in self._processes:
            proc.send(msg)

    def poll_stop(self, effective_tick: int) -> StopEvent | None:
        """Non-blocking check for a settled ``FAIL`` from any ``can_end_trial`` evaluator."""
        if not self.end_on_settled or self.stop_event is not None:
            return None
        for proc in self._processes:
            if not proc.can_end_trial:
                continue
            settled = proc.settled_fail()
            if settled is not None:
                proc.mark_effective_tick(effective_tick)
                self.stop_event = StopEvent(
                    reason=VERDICT_SETTLED_END,
                    evaluator_id=proc.eval_id,
                    check=settled.check,
                    detail=settled.detail,
                    trigger_tick=settled.tick,
                    effective_tick=effective_tick,
                )
                return self.stop_event
        return None

    def finish_all(
        self,
        *,
        trial_end: str,
        timeout_s: float = DEFAULT_LIVE_FINISH_TIMEOUT_S,
    ) -> dict[str, LiveFinishedEvaluator]:
        """Send ``end`` to every live evaluator and collect their traces within ``timeout_s``."""
        reason = wire_end_reason(trial_end)
        deadline = time.monotonic() + timeout_s
        finished: dict[str, LiveFinishedEvaluator] = {}
        try:
            for proc in self._processes:
                finished[proc.eval_id] = proc.finish(
                    end_reason=reason,
                    delivered_ticks=self.delivered_ticks,
                    deadline=deadline,
                )
        except Exception:
            self.abort_all()
            raise
        return finished

    def abort_all(self) -> None:
        for proc in self._processes:
            proc.abort()


def extract_settled_tick(payload: dict[str, Any]) -> int | None:
    """Return an optional integer ``settled_tick`` from an evaluator result payload."""
    for holder in (payload, payload.get("live")):
        if isinstance(holder, dict):
            val = holder.get("settled_tick")
            if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                return val
    return None


def compare_live_and_replay(
    *,
    live: LiveFinishedEvaluator,
    live_verdict: str,
    live_result_sha256: str,
    replay_verdict: str,
    replay_result_sha256: str,
    replay_settled_tick: int | None = None,
) -> LiveComparison:
    """Compare live and replay outcomes for one evaluator and decide its fold verdict.

    Agreement requires:
    - ``live_verdict == replay_verdict``;
    - if live settled, ``settled.verdict`` matches both verdicts (and ``replay_settled_tick``
      equals ``settled.tick`` when replay reports one);
    - if live stayed ``open`` at ``end``, it processed every delivered tick
      (``highest_processed_tick >= delivered_ticks``) and replay did not produce ``FAIL``.
      Missing observations are never a ``PASS``.

    On disagreement, neither provisional verdict enters the grade fold: the evaluator contributes
    ``INCONCLUSIVE`` with ``evaluator-nondeterminism`` recorded in ``live.json``.
    """
    reasons: list[str] = []
    if live_verdict != replay_verdict:
        reasons.append(f"verdict mismatch: live={live_verdict} vs replay={replay_verdict}")
    if live.settled is not None:
        if live.settled.verdict != live_verdict:
            reasons.append(
                f"live settled verdict {live.settled.verdict} disagreed with live result "
                f"{live_verdict}"
            )
        if live.settled.verdict != replay_verdict:
            reasons.append(
                f"live settled verdict {live.settled.verdict} disagreed with replay result "
                f"{replay_verdict}"
            )
        if replay_settled_tick is not None and replay_settled_tick != live.settled.tick:
            reasons.append(
                f"settled tick mismatch: live={live.settled.tick} vs replay={replay_settled_tick}"
            )
    else:
        if live.highest_processed_tick < live.delivered_ticks:
            reasons.append(
                f"live evaluator stayed open after processing {live.highest_processed_tick} of "
                f"{live.delivered_ticks} delivered ticks"
            )
        if replay_verdict == "FAIL":
            reasons.append("replay produced FAIL that live evaluator did not settle")

    agreement = not reasons
    integrity_error = (
        None
        if agreement
        else {
            "reason": NONDETERMINISM_REASON,
            "detail": "; ".join(reasons),
        }
    )
    verdict_for_fold = replay_verdict if agreement else "INCONCLUSIVE"
    entry: dict[str, Any] = {
        "id": live.eval_id,
        "can_end_trial": live.can_end_trial,
        "delivered_ticks": live.delivered_ticks,
        "highest_processed_tick": live.highest_processed_tick,
        "trigger_tick": live.trigger_tick,
        "effective_tick": live.effective_tick,
        "live_verdict": live_verdict,
        "replay_verdict": replay_verdict,
        "live_result_sha256": live_result_sha256,
        "replay_result_sha256": replay_result_sha256,
        "agreement": agreement,
        "integrity_error": integrity_error,
        "settled": live.settled.to_record() if live.settled is not None else None,
        "messages": live.messages,
    }
    return LiveComparison(
        agreement=agreement,
        verdict_for_fold=verdict_for_fold,
        integrity_error=integrity_error,
        record_entry=entry,
    )


def build_live_record(
    session: LiveSession,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble ``live.json`` for schema validation and recording under ``live-record``."""
    return {
        "protocol": LIVE_PROTOCOL,
        "end_on_settled": session.end_on_settled,
        "delivered_ticks": session.delivered_ticks,
        "stop_event": session.stop_event.to_record() if session.stop_event is not None else None,
        "evaluators": entries,
    }


def start_live_session(
    *,
    specs: list[dict[str, Any]],
    scratch: Path,
    expand_arguments: Callable[[list[Any], dict[str, str | None], str], list[str]],
    optional_paths: dict[str, str | None],
    begin_payload: dict[str, Any],
    end_on_settled: bool,
    error_cls: type[Exception],
) -> LiveSession | None:
    """Start all live evaluators declared in ``specs``, or return ``None`` if none declare ``live``."""
    processes: list[LiveEvaluatorProcess] = []
    try:
        for position, spec in enumerate(specs):
            live_cfg = spec.get("live")
            if live_cfg is None:
                continue
            eval_id = spec["id"]
            module = spec["entrypoint"]["module"]
            work_dir = scratch / "live-evaluators" / str(position)
            result_file = work_dir / "result.json"
            result_subdir = work_dir / "out"
            result_subdir.mkdir(parents=True, exist_ok=True)
            variables: dict[str, str | None] = {
                "evidence_manifest": None,
                "result": str(result_file),
                "result_dir": str(result_subdir),
                **optional_paths,
            }
            cmd_args = expand_arguments(live_cfg["arguments"], variables, eval_id)
            proc = LiveEvaluatorProcess(
                eval_id=eval_id,
                module=module,
                cmd_args=cmd_args,
                exit_codes=spec["exit_codes"],
                can_end_trial=bool(live_cfg.get("can_end_trial", False)),
                work_dir=work_dir,
                result_file=result_file,
                result_subdir=result_subdir,
                error_cls=error_cls,
            )
            processes.append(proc)
    except Exception:
        for proc in processes:
            proc.abort()
        raise

    if not processes:
        return None
    session = LiveSession(processes, end_on_settled=end_on_settled)
    session.start(begin_payload)
    return session
