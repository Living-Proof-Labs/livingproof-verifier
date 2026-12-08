# SPDX-License-Identifier: Apache-2.0
"""Clean wheel installation test: dependencies at their declared floors, entry point, fixture run."""

import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from packaging.requirements import Requirement
from packaging.version import Version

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


def _declared_requirements(wheel: Path) -> list[Requirement]:
    """Every Requires-Dist of the wheel that applies to this interpreter, from its own METADATA."""
    with zipfile.ZipFile(wheel) as archive:
        meta = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        lines = archive.read(meta).decode("utf-8").splitlines()
    requirements = [
        Requirement(line.split(":", 1)[1].strip())
        for line in lines
        if line.startswith("Requires-Dist:")
    ]
    return [r for r in requirements if r.marker is None or r.marker.evaluate({"extra": ""})]


def _pinned_commit(requirement: Requirement) -> str | None:
    """The commit of a ``git+...@<sha>`` direct reference, else None.

    Draft only: livingproof-sim and livingproof-results are pinned to unreleased
    commits until their releases exist; then every dependency has a ">=" floor again.
    """
    if not requirement.url:
        return None
    match = re.fullmatch(
        r"git\+https://github\.com/Living-Proof-Labs/[\w.-]+@([0-9a-f]{40})", requirement.url
    )
    assert match, f"unexpected direct reference {requirement}"
    return match.group(1)


def _floor(requirement: Requirement) -> Version:
    (spec,) = [s for s in requirement.specifier if s.operator == ">="]
    return Version(spec.version)


def test_clean_wheel_install_pulls_every_dependency_at_its_declared_floor(tmp_path):
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    for source in (ROOT, ROOT / "tests/fixtures/evaluator"):
        _run(
            [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", wheels_dir],
            source,
        )
    verifier_wheel = next(wheels_dir.glob("livingproof_verifier-*.whl"))
    evaluator_wheel = next(wheels_dir.glob("livingproof_fixture_evaluator-*.whl"))

    env_dir = tmp_path / "clean-env"
    _run(["uv", "venv", "--python", sys.executable, env_dir], tmp_path)
    bin_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / "python"
    # The wheel's own dependency specs are passed as direct requirements, so lowest-direct
    # resolves each of them to its floor rather than to whatever is newest on the index.
    requirements = _declared_requirements(verifier_wheel)
    assert {r.name for r in requirements} >= {"click", "livingproof-results"}
    _run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            python,
            "--no-cache",
            "--resolution",
            "lowest-direct",
            verifier_wheel,
            evaluator_wheel,
            *(str(r) for r in requirements),
        ],
        tmp_path,
    )

    for requirement in requirements:
        commit = _pinned_commit(requirement)
        if commit is not None:
            direct_url = _run(
                [
                    python,
                    "-c",
                    (
                        "from importlib.metadata import distribution; "
                        f"print(distribution({requirement.name!r}).read_text('direct_url.json'))"
                    ),
                ],
                tmp_path,
            )
            assert json.loads(direct_url)["vcs_info"]["commit_id"] == commit, requirement.name
            continue
        installed = _run(
            [
                python,
                "-c",
                f"from importlib.metadata import version; print(version({requirement.name!r}))",
            ],
            tmp_path,
        ).strip()
        assert Version(installed) == _floor(requirement), requirement.name

    ep_check = _run(
        [
            python,
            "-c",
            (
                "from importlib.metadata import entry_points; "
                "import click; "
                "eps = [e for e in entry_points(group='livingproof.commands') if e.name == 'verifier']; "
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
    run_help = _run([cli, "run", "--help"], tmp_path)
    assert "--config" in run_help
    assert "--sim" in run_help

    out_dir = tmp_path / "run-output"
    fixture_cfg = ROOT / "fixtures/local/config.json"
    run_out = _run([cli, "run", "--config", fixture_cfg, "--output", out_dir], tmp_path)
    assert "PASS" in run_out

    (run_json,) = out_dir.glob("runs/*/run.json")
    doc = json.loads(run_json.read_text(encoding="utf-8"))
    assert doc["format"] == "livingproof-run-result/2.0.0"
    assert doc["verdict"] == "PASS"
    assert doc["evaluators"][0]["id"] == "fixture-evaluator"
    assert {a["role"] for a in doc["artifacts"]} == {"evaluator-result", "evidence-manifest"}

    # The installed results package's own CLI accepts the run folder against its shipped schema.
    verified = _run([bin_dir / "livingproof-results", "verify", run_json.parent], tmp_path)
    assert doc["id"] in verified
    assert "simulator" not in doc["provenance"]

    # The installed mock simulator runs the fixture trial, in its world, beside the mock robot.
    sim_out = tmp_path / "sim-output"
    sim_run = _run(
        [
            cli,
            "run",
            "--config",
            fixture_cfg,
            "--output",
            sim_out,
            "--robot",
            "mock",
            "--sim",
            "mock",
        ],
        tmp_path,
    )
    assert "PASS" in sim_run
    (sim_json,) = sim_out.glob("runs/*/run.json")
    sim_doc = json.loads(sim_json.read_text(encoding="utf-8"))
    simulator = sim_doc["provenance"]["simulator"]
    assert simulator["name"] == "mock"
    assert simulator["distribution"] == "livingproof-sim"
    sim_version = _run(
        [python, "-c", "from importlib.metadata import version; print(version('livingproof-sim'))"],
        tmp_path,
    ).strip()
    assert simulator["version"] == sim_version
    trial = sim_doc["trial"]["name"]
    assert sorted(a["path"] for a in sim_doc["artifacts"] if a["role"] == "observation") == [
        f"trials/{trial}/observation/observations.mcap",
        f"trials/{trial}/observation/sim-observations.mcap",
    ]
    assert sim_doc["id"] in _run(
        [bin_dir / "livingproof-results", "verify", sim_json.parent], tmp_path
    )
