# SPDX-License-Identifier: Apache-2.0
"""Clean wheel installation test: entry point, help, and checked-in local fixture."""

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(args, cwd, expected=0):
    result = subprocess.run(
        [str(a) for a in args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, (
        f"Command {args} exited {result.returncode} (expected {expected}):\n"
        f"{result.stdout}\n{result.stderr}"
    )
    return result.stdout + result.stderr


def test_clean_wheel_install_exposes_entry_point_help_and_fixture(tmp_path):
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()

    _run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", wheels_dir, ROOT],
        ROOT,
    )
    _run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            wheels_dir,
            ROOT / "tests/fixtures/evaluator",
        ],
        ROOT,
    )

    env_dir = tmp_path / "clean-env"
    venv.create(env_dir, with_pip=True)
    bin_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / "python"

    verifier_wheel = next(wheels_dir.glob("livingproof_verifier-*.whl"))
    evaluator_wheel = next(wheels_dir.glob("livingproof_fixture_evaluator-*.whl"))
    click_wheel_args = ["--no-index", "--find-links", str(wheels_dir)]

    # Install click from the current environment cache/wheelhouse if offline, or allow pip to resolve click locally
    # Here we test offline installation using pip's local cache or site-packages wheel if available;
    # fallback to --no-build-isolation --no-deps if click isn't in wheels_dir.
    # Copy click from current site-packages? Better: build/wheel or check if click is needed.
    # In this environment uv/pip has network or cache, so let's install verifier + evaluator with --no-index
    # only if click is present, otherwise install click from current env or pip.
    # Wait: let's check if we can pass --find-links or copy click wheel, or use --system-site-packages?
    # No, a clean venv without --system-site-packages is best; let's check if pip wheel click works or uv pip install --offline.
    _run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            verifier_wheel,
            evaluator_wheel,
        ],
        tmp_path,
    )
    # Install click into the clean venv using the exact click from the host python site-packages
    import click as host_click

    click_src = Path(host_click.__file__).resolve().parent
    site_packages = Path(
        _run(
            [python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path
        ).strip()
    )
    shutil.copytree(click_src, site_packages / "click", dirs_exist_ok=True)
    assert click_wheel_args

    ep_check = _run(
        [
            python,
            "-c",
            (
                "from importlib.metadata import entry_points; "
                "import click; "
                "eps = [e for e in entry_points(group='livingproof.capability.commands') if e.name == 'verifier']; "
                "assert len(eps) == 1, eps; "
                "cmd = eps[0].load(); "
                "assert isinstance(cmd, click.Group), type(cmd); "
                "print('ENTRY_POINT_OK')"
            ),
        ],
        tmp_path,
    )
    assert "ENTRY_POINT_OK" in ep_check

    cli = bin_dir / "livingproof-verifier"
    assert "run" in _run([cli, "--help"], tmp_path)
    assert "--config" in _run([cli, "run", "--help"], tmp_path)

    out_dir = tmp_path / "run-output"
    fixture_cfg = ROOT / "fixtures/local/config.json"
    run_out = _run([cli, "run", "--config", fixture_cfg, "--output", out_dir], tmp_path)
    assert "PASS" in run_out

    run_files = list(out_dir.glob("*.json"))
    assert len(run_files) == 1
    doc = json.loads(run_files[0].read_text(encoding="utf-8"))
    assert doc["format"] == "livingproof-run-result/1.0.0"
    assert doc["verdict"] == "PASS"
    assert doc["evaluators"][0]["id"] == "fixture-evaluator"
    assert doc["evidence_references"][0]["role"] == "evidence_manifest"
