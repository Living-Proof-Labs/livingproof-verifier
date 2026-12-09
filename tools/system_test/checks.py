# SPDX-License-Identifier: Apache-2.0
"""Install the candidate wheel in the runtime image, run mock verification, and assert outputs."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from mcap.reader import make_reader


def check_installed_dependencies(
    package: str = "livingproof-verifier",
    *,
    pip_check_output: str | None = None,
) -> None:
    """Fail with a clear message if ``pip check`` reports broken requirements for ``package``."""
    if pip_check_output is None:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "check"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return
        pip_check_output = proc.stdout + proc.stderr
    prefix = package.lower()
    matching = [
        line.strip()
        for line in pip_check_output.splitlines()
        if line.strip() and prefix in line.lower()
    ]
    if matching:
        raise AssertionError(
            f"Incompatible dependencies for {package} in runtime image: " + "; ".join(matching)
        )


def verify_installed_version(
    expected_version: str,
    *,
    installed_version: str | None = None,
    cli_output: str | None = None,
) -> None:
    """Assert that the installed distribution and CLI report ``expected_version``."""
    actual = (
        installed_version
        if installed_version is not None
        else package_version("livingproof-verifier")
    )
    if actual != expected_version:
        raise AssertionError(
            f"Installed livingproof-verifier version {actual!r} does not match "
            f"built wheel version {expected_version!r}."
        )
    if cli_output is None:
        proc = subprocess.run(
            ["livingproof-verifier", "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        cli_output = proc.stdout + proc.stderr
    if expected_version not in cli_output:
        raise AssertionError(
            f"livingproof-verifier --version output {cli_output.strip()!r} "
            f"does not contain {expected_version!r}."
        )


def _parse_result_file(result_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in result_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    return values


def _count_mcap_messages(mcap_path: Path) -> int:
    with mcap_path.open("rb") as handle:
        reader = make_reader(handle)
        return sum(1 for _ in reader.iter_messages())


def verify_run_result(
    run_dir: Path,
    expected_version: str,
    *,
    expected_evaluator: str = "mock-evaluator-pass",
    expected_verdict: str = "PASS",
    result_file: Path | None = None,
) -> dict[str, Any]:
    """Assert run.json, provenance, evaluator result, and non-empty MCAP observations."""
    if result_file is not None:
        if not result_file.is_file():
            raise AssertionError(f"Result file was not written at {result_file}.")
        kv = _parse_result_file(result_file)
        if kv.get("verdict") != expected_verdict:
            raise AssertionError(
                f"Expected result-file verdict {expected_verdict!r}, got {kv.get('verdict')!r}."
            )

    run_json_path = run_dir / "run.json"
    if not run_json_path.is_file():
        raise AssertionError(f"Missing run.json at {run_json_path}.")

    doc = json.loads(run_json_path.read_text(encoding="utf-8"))
    verdict = doc.get("verdict")
    if verdict != expected_verdict:
        raise AssertionError(f"Expected run verdict {expected_verdict!r}, got {verdict!r}.")

    provenance = doc.get("provenance")
    recorded_version = provenance.get("verifier_version") if isinstance(provenance, dict) else None
    if recorded_version != expected_version:
        raise AssertionError(
            f"Expected provenance.verifier_version {expected_version!r}, got {recorded_version!r}."
        )

    artifacts_by_id = {
        art["id"]: art for art in doc.get("artifacts", []) if isinstance(art, dict) and "id" in art
    }

    evaluators = [
        ev
        for ev in doc.get("evaluators", [])
        if isinstance(ev, dict) and ev.get("id") == expected_evaluator
    ]
    if not evaluators:
        raise AssertionError(
            f"Expected evaluator {expected_evaluator!r} in run.json evaluators, "
            f"got {[ev.get('id') for ev in doc.get('evaluators', [])]}."
        )
    ev = evaluators[0]
    if ev.get("verdict") != expected_verdict:
        raise AssertionError(
            f"Expected evaluator {expected_evaluator!r} verdict {expected_verdict!r}, "
            f"got {ev.get('verdict')!r}."
        )
    ev_artifact_ids = ev.get("artifacts") or []
    if not ev_artifact_ids:
        raise AssertionError(
            f"Evaluator {expected_evaluator!r} recorded no artifact references in run.json."
        )
    for art_id in ev_artifact_ids:
        art = artifacts_by_id.get(art_id)
        if not art or not isinstance(art.get("path"), str):
            raise AssertionError(
                f"Evaluator {expected_evaluator!r} references missing artifact {art_id!r}."
            )
        art_path = run_dir / art["path"]
        if not art_path.is_file():
            raise AssertionError(
                f"Evaluator {expected_evaluator!r} result artifact missing at {art_path}."
            )

    obs_artifacts = [
        art
        for art in doc.get("artifacts", [])
        if isinstance(art, dict) and art.get("role") == "observation"
    ]
    if not obs_artifacts:
        raise AssertionError("Expected at least one observation artifact in run.json.")

    for obs in obs_artifacts:
        obs_rel = obs.get("path")
        if not obs_rel or not isinstance(obs_rel, str):
            raise AssertionError(f"Observation artifact missing 'path': {obs!r}")
        obs_path = run_dir / obs_rel
        if not obs_path.is_file():
            raise AssertionError(f"Observation MCAP file missing at {obs_path}.")
        count = _count_mcap_messages(obs_path)
        if count < 1:
            raise AssertionError(
                f"Expected at least 1 MCAP observation message in {obs_path}, found {count}."
            )

    return doc


def _run_checked(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().replace("\n", " | ")
        suffix = f": {detail}" if detail else ""
        raise SystemExit(f"Command {subprocess.list2cmdline(cmd)} exited {proc.returncode}{suffix}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run and verify the mock system test in-image.")
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--wheel-dir", type=Path, default=Path("/mnt/dist"))
    parser.add_argument("--config", type=Path, default=Path("/mnt/fixtures/config.json"))
    parser.add_argument("--output", type=Path, default=Path("/mnt/out"))
    parser.add_argument("--evaluator-descriptor", default="mock-evaluator-pass.json")
    parser.add_argument("--expected-evaluator", default="mock-evaluator-pass")
    parser.add_argument("verifier_args", nargs="*")
    args = parser.parse_args(argv)

    wheels = sorted(args.wheel_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"Expected 1 wheel in {args.wheel_dir}, found {len(wheels)}.")

    _run_checked(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--force-reinstall",
            str(wheels[0]),
        ]
    )
    check_installed_dependencies()
    verify_installed_version(args.expected_version)

    import livingproof_evaluator_mock as mock_eval

    descriptor_path = Path(str(mock_eval.DESCRIPTORS_ROOT / args.evaluator_descriptor))
    if not descriptor_path.is_file():
        raise SystemExit(f"Mock evaluator descriptor not found: {descriptor_path}")

    result_file = Path("/tmp/result.env")
    result_file.unlink(missing_ok=True)
    _run_checked(
        [
            "livingproof",
            "verifier",
            "run",
            "--config",
            str(args.config),
            "--output",
            str(args.output),
            "--evaluator",
            str(descriptor_path),
            "--result-file",
            str(result_file),
            *args.verifier_args,
        ]
    )

    kv = _parse_result_file(result_file)
    run_json_str = kv.get("run_json")
    if not run_json_str:
        raise SystemExit(f"Result file {result_file} did not record run_json.")
    run_dir = Path(run_json_str).parent

    verify_run_result(
        run_dir,
        args.expected_version,
        expected_evaluator=args.expected_evaluator,
        result_file=result_file,
    )
    _run_checked(["livingproof-results", "verify", str(run_dir)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
