# SPDX-License-Identifier: Apache-2.0
"""run.json provenance.robot version and entry point, and provenance.packages (#143)."""

from __future__ import annotations

import json
from importlib.metadata import PathDistribution, distribution
from pathlib import Path

import pytest
from livingproof_results import assert_conforms, verify_run

from livingproof_verifier.runner import (
    IMAGE_VERSION_ENV,
    livingproof_packages,
    run_verification,
)
from test_robot_sim_refs import _register_fake_g1, _setup_workspace


def _dist(root: Path, name: str, version: str, *, direct_url: bool = False):
    info = root / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n", encoding="utf-8"
    )
    if direct_url:
        (info / "direct_url.json").write_text(
            json.dumps({"url": "file:///mnt/wheels/x.whl", "archive_info": {}}), encoding="utf-8"
        )
    return PathDistribution(info)


def test_robot_provenance_names_the_distribution_version_and_entry_point(tmp_path, monkeypatch):
    _register_fake_g1(tmp_path / "g1-pkg", monkeypatch, version="5.0.1")
    ws = _setup_workspace(tmp_path, monkeypatch, robot="unitree-g1@5.0.1")
    outcome = run_verification(ws["config"], ws["out"])
    assert outcome.result["provenance"]["robot"] == {
        "name": "g1",
        "distribution": "livingproof-unitree-g1",
        "version": "5.0.1",
        "entry_point": "lpl_g1.robot:make_robot",
    }
    verify_run(outcome.result_path.parent)
    assert_conforms(outcome.result_path.parent)


def test_packages_list_sources_inside_an_image(tmp_path):
    dists = [
        _dist(tmp_path / "a", "livingproof-robot", "4.0.15"),
        _dist(tmp_path / "b", "livingproof_unitree_go1", "4.0.18.dev3", direct_url=True),
        _dist(tmp_path / "c", "livingproof-verifier", "20.11.4"),
        _dist(tmp_path / "d", "requests", "2.0.0"),
        _dist(tmp_path / "e", "livingproof-robot", "0.0.1"),
    ]
    assert livingproof_packages(in_image=True, installed_records=None, dists=dists) == [
        {"distribution": "livingproof-robot", "version": "4.0.15", "source": "image"},
        {
            "distribution": "livingproof-unitree-go1",
            "version": "4.0.18.dev3",
            "source": "installed",
        },
        {"distribution": "livingproof-verifier", "version": "20.11.4", "source": "image"},
    ]


def test_a_distribution_reported_by_livingproof_install_is_installed(tmp_path):
    dists = [_dist(tmp_path / "a", "livingproof-robot", "4.0.15")]
    records = [
        {"name": "livingproof_robot", "version": "4.0.15", "wheel": "x.whl", "sha256": "0" * 64}
    ]
    (package,) = livingproof_packages(in_image=True, installed_records=records, dists=dists)
    assert package["source"] == "installed"


def test_outside_an_image_nothing_is_from_the_image(tmp_path):
    dists = [_dist(tmp_path / "a", "livingproof-robot", "4.0.15")]
    (package,) = livingproof_packages(in_image=False, installed_records=None, dists=dists)
    assert package["source"] == "installed"


def test_a_real_run_in_an_image_records_the_packages(tmp_path, monkeypatch):
    monkeypatch.setenv(IMAGE_VERSION_ENV, "17.1.3")
    ws = _setup_workspace(tmp_path, monkeypatch)
    outcome = run_verification(ws["config"], ws["out"])
    packages = outcome.result["provenance"]["packages"]
    by_name = {package["distribution"]: package for package in packages}
    assert [p["distribution"] for p in packages] == sorted(by_name)
    assert by_name["livingproof-robot"]["version"] == distribution("livingproof-robot").version
    assert by_name["livingproof-robot"]["source"] == "image"
    assert all(name.startswith("livingproof") for name in by_name)
    verify_run(outcome.result_path.parent)
    assert_conforms(outcome.result_path.parent)


@pytest.mark.parametrize("name", ["livingproof-verifier"])
def test_the_verifier_itself_is_listed(tmp_path, monkeypatch, name):
    monkeypatch.delenv(IMAGE_VERSION_ENV, raising=False)
    ws = _setup_workspace(tmp_path, monkeypatch)
    outcome = run_verification(ws["config"], ws["out"])
    by_name = {p["distribution"]: p for p in outcome.result["provenance"]["packages"]}
    assert by_name[name]["version"] == distribution(name).version
    assert by_name[name]["source"] == "installed"
