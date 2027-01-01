# SPDX-License-Identifier: Apache-2.0
"""Tests for package-based evaluator descriptor references."""

from __future__ import annotations

import json
import os
import sys
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from livingproof_verifier.cli import verify
from livingproof_verifier.runner import VerificationExecutionError, run_verification


def _mock_robot_ref() -> str:
    return f"mock@{distribution('livingproof-robot').version}"


def _mock_sim_ref() -> str:
    return f"mock@{distribution('livingproof-sim').version}"


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _write_eval_module(
    root: Path,
    pkg_mod: str,
    *,
    verdict: str = "PASS",
    fail_import: bool = False,
    result_version: str | None = "1.2.3",
) -> None:
    mod_dir = root / pkg_mod
    mod_dir.mkdir(parents=True, exist_ok=True)
    init_body = (
        'raise RuntimeError("FAIL_ON_IMPORT: evaluator package imported during resolution")\n'
        if fail_import
        else "# SPDX-License-Identifier: Apache-2.0\n"
    )
    (mod_dir / "__init__.py").write_text(init_body, encoding="utf-8")
    main_code = f"""# SPDX-License-Identifier: Apache-2.0
import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result-out", required=True)
    parser.add_argument("--eval-id", required=True)
    parser.add_argument("--thresholds-out")
    args = parser.parse_args()
    out = Path(args.result_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    eval_block = {{"id": args.eval_id, "title": args.eval_id}}
    if {result_version!r} is not None:
        eval_block["version"] = {result_version!r}
    payload = {{
        "format": "livingproof-evaluator-result/1",
        "evaluator": eval_block,
        "verdict": {verdict!r},
    }}
    out.write_text(json.dumps(payload), encoding="utf-8")
    if args.thresholds_out:
        t_out = Path(args.thresholds_out)
        t_out.parent.mkdir(parents=True, exist_ok=True)
        t_out.write_text(json.dumps({{"eval_id": args.eval_id, "limit": 1.0}}), encoding="utf-8")


if __name__ == "__main__":
    main()
"""
    (mod_dir / "__main__.py").write_text(main_code, encoding="utf-8")


def _descriptor(
    eval_id: str,
    module: str,
    *,
    fmt: str = "livingproof-evaluator-implementation/2",
    package_name: str | None = None,
    grading: str = "none",
    with_thresholds: bool = False,
) -> dict[str, Any]:
    arguments: list[Any] = [
        "--result-out",
        "{result}",
        "--eval-id",
        eval_id,
    ]
    if with_thresholds:
        arguments.extend(["--thresholds-out", "{result_dir}/thresholds.json"])
    doc: dict[str, Any] = {
        "format": fmt,
        "id": eval_id,
        "grading": grading,
        "entrypoint": {"module": module},
        "arguments": arguments,
        "exit_codes": {"0": "result"},
    }
    if package_name is not None:
        doc["package"] = {"name": package_name, "version": "1.2.3"}
    return doc


def _create_dist_info(
    site_packages: Path,
    dist_name: str,
    version: str,
    record_paths: list[str],
    *,
    direct_url: dict[str, Any] | None = None,
    pth_files: dict[str, str] | None = None,
    top_level: list[str] | None = None,
) -> Path:
    dist_prefix = dist_name.replace("-", "_").replace(".", "_")
    dist_info = site_packages / f"{dist_prefix}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    entries = [*record_paths, f"{dist_info.name}/METADATA,,", f"{dist_info.name}/RECORD,,"]
    if direct_url is not None:
        (dist_info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
        entries.append(f"{dist_info.name}/direct_url.json,,")
    if top_level is not None:
        (dist_info / "top_level.txt").write_text("\n".join(top_level) + "\n", encoding="utf-8")
        entries.append(f"{dist_info.name}/top_level.txt,,")
    if pth_files:
        for pth_name, content in pth_files.items():
            (site_packages / pth_name).write_text(content, encoding="utf-8")
            entries.append(f"{pth_name},,")
    (dist_info / "RECORD").write_text("\n".join(entries) + "\n", encoding="utf-8")
    return dist_info


def _install_site_packages(monkeypatch: pytest.MonkeyPatch, site_packages: Path) -> None:
    site_packages.mkdir(parents=True, exist_ok=True)
    monkeypatch.syspath_prepend(str(site_packages))
    existing = os.environ.get("PYTHONPATH", "")
    new_pp = f"{site_packages}{os.pathsep}{existing}" if existing else str(site_packages)
    monkeypatch.setenv("PYTHONPATH", new_pp)


def _write_config(
    tmp_path: Path,
    evaluators: list[Any],
    *,
    name: str = "cfg.json",
    trial_name: str = "pkg-ref-trial",
) -> Path:
    cfg = {
        "format": "livingproof-verifier-config/2.0.0",
        "trial": {
            "name": trial_name,
            "robot": _mock_robot_ref(),
            "sim": _mock_sim_ref(),
        },
        "evaluators": evaluators,
    }
    return _write_json(tmp_path / name, cfg)


def _forbid_robot_and_sim_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import livingproof_verifier.runner as runner_mod

    def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Robot/sim resolution should not run on invalid evaluator config")

    monkeypatch.setattr(runner_mod, "_resolve_robot_ref", _fail)
    monkeypatch.setattr(runner_mod, "_resolve_sim_ref", _fail)


@pytest.mark.parametrize(
    "fmt", ["livingproof-evaluator-implementation/1", "livingproof-evaluator-implementation/2"]
)
def test_wheel_primary_descriptor_formats_run_and_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "eval_one")
    pkg_meta = "livingproof-eval-one" if fmt.endswith("/2") else None
    _write_json(
        site / "eval_one" / "livingproof-evaluator.json",
        _descriptor("eval-one", "eval_one", fmt=fmt, package_name=pkg_meta, grading="robot"),
    )
    _create_dist_info(
        site,
        "livingproof-eval-one",
        "1.2.3",
        [
            "eval_one/__init__.py,,",
            "eval_one/__main__.py,,",
            "eval_one/livingproof-evaluator.json,,",
        ],
    )

    cfg = _write_config(
        tmp_path,
        [{"package": "livingproof-eval-one", "version": "1.2.3"}],
    )
    out = tmp_path / "results"
    outcome = run_verification(cfg, out)
    assert outcome.verdict == "PASS"
    run_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert [e["id"] for e in run_doc["evaluators"]] == ["eval-one"]
    assert run_doc["evaluators"][0]["verdict"] == "PASS"


def test_canonical_package_name_and_shorthand_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "pkg_alpha")
    _write_eval_module(site, "pkg_beta")
    _write_json(
        site / "pkg_alpha" / "livingproof-evaluator.json",
        _descriptor("alpha", "pkg_alpha", package_name="Pkg.Alpha_Eval"),
    )
    _write_json(
        site / "pkg_beta" / "livingproof-evaluator.json",
        _descriptor("beta", "pkg_beta", package_name="pkg-beta"),
    )
    _create_dist_info(
        site,
        "pkg_alpha.eval",
        "2.0.1",
        [
            "pkg_alpha/__init__.py,,",
            "pkg_alpha/__main__.py,,",
            "pkg_alpha/livingproof-evaluator.json,,",
        ],
    )
    _create_dist_info(
        site,
        "pkg-beta",
        "3.1.0",
        [
            "pkg_beta/__init__.py,,",
            "pkg_beta/__main__.py,,",
            "pkg_beta/livingproof-evaluator.json,,",
        ],
    )

    cfg = _write_config(
        tmp_path,
        [
            "pkg-alpha-eval@2.0.1",
            {"package": "pkg-beta@3.1.0"},
        ],
    )
    outcome = run_verification(cfg, tmp_path / "results")
    assert outcome.verdict == "PASS"
    run_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert [e["id"] for e in run_doc["evaluators"]] == ["alpha", "beta"]


def test_editable_direct_url_root_and_src_multi_descriptor_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)

    # Repo A: root livingproof-evaluator.json in editable checkout + decoys in ignored dirs
    repo_a = tmp_path / "repo_a"
    _write_eval_module(repo_a / "src", "edit_root")
    _write_json(
        repo_a / "livingproof-evaluator.json",
        _descriptor("edit-root", "edit_root", package_name="edit-root-eval"),
    )
    for decoy_dir in ("tests", "examples", "fixtures", ".venv/site"):
        _write_json(
            repo_a / decoy_dir / "livingproof-evaluator.json",
            _descriptor("decoy", "edit_root", package_name="wrong-pkg"),
        )
    _create_dist_info(
        site,
        "edit-root-eval",
        "0.5.0",
        [],
        direct_url={"dir_info": {"editable": True}, "url": repo_a.as_uri()},
        pth_files={"_edit_root.pth": "import _edit_root_finder\n"},
    )
    monkeypatch.setenv("PYTHONPATH", f"{repo_a / 'src'}{os.pathsep}{os.environ['PYTHONPATH']}")

    # Repo B: hatchling-style editable checkout mimicking livingproof-evaluator layout
    repo_b = tmp_path / "repo_b"
    _write_eval_module(repo_b / "src", "multi_mock", verdict="PASS")
    _write_json(
        repo_b / "src" / "multi_mock" / "descriptors" / "mock-pass.json",
        _descriptor("mock-pass", "multi_mock", package_name="multi-eval"),
    )
    _write_json(
        repo_b / "src" / "multi_mock" / "descriptors" / "mock-fail.json",
        _descriptor("mock-fail", "multi_mock", package_name="multi-eval"),
    )
    # Example declaring another package.name MUST be ignored cleanly
    _write_json(
        repo_b / "src" / "multi_schema" / "examples" / "implementation" / "other.json",
        _descriptor("other-eval", "other_mod", package_name="other-eval-pkg"),
    )
    # Top-level unbundled copy in repo_b/mock/ MUST NOT duplicate src descriptors
    _write_json(
        repo_b / "mock" / "mock-pass.json",
        _descriptor("mock-pass", "multi_mock", package_name="multi-eval"),
    )
    _create_dist_info(
        site,
        "multi-eval",
        "1.9.0",
        [],
        direct_url={"dir_info": {"editable": True}, "url": repo_b.as_uri()},
        pth_files={"_multi_eval.pth": "import _multi_eval_finder\n"},
    )
    monkeypatch.setenv("PYTHONPATH", f"{repo_b / 'src'}{os.pathsep}{os.environ['PYTHONPATH']}")

    cfg = _write_config(
        tmp_path,
        [
            {"package": "edit-root-eval", "version": "0.5.0"},
            {"package": "multi-eval", "version": "1.9.0", "id": "mock-pass"},
        ],
    )
    outcome = run_verification(cfg, tmp_path / "results")
    assert outcome.verdict == "PASS"
    run_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert [e["id"] for e in run_doc["evaluators"]] == ["edit-root", "mock-pass"]


def test_editable_hatchling_force_include_deduplicates_identical_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)

    repo = tmp_path / "force_inc_repo"
    _write_eval_module(repo / "src", "force_inc_eval")
    primary_desc = _descriptor("force-inc", "force_inc_eval", package_name="force-inc-eval")
    secondary_desc = _descriptor("force-inc-alt", "force_inc_eval", package_name="force-inc-eval")
    _write_json(repo / "livingproof-evaluator.json", primary_desc)
    _write_json(repo / "src" / "force_inc_eval" / "descriptors" / "alt.json", secondary_desc)

    # Hatchling force-include copies mapped files into site-packages (recorded in RECORD)
    # alongside direct_url.json editable=true pointing at the checkout root.
    _write_json(site / "force_inc_eval" / "livingproof-evaluator.json", primary_desc)
    _write_json(site / "force_inc_eval" / "descriptors" / "alt.json", secondary_desc)
    _create_dist_info(
        site,
        "force-inc-eval",
        "1.2.3",
        [
            "force_inc_eval/livingproof-evaluator.json,,",
            "force_inc_eval/descriptors/alt.json,,",
        ],
        direct_url={"dir_info": {"editable": True}, "url": repo.as_uri()},
        pth_files={"_force_inc_eval.pth": "import _force_inc_eval_finder\n"},
    )
    monkeypatch.setenv("PYTHONPATH", f"{repo / 'src'}{os.pathsep}{os.environ['PYTHONPATH']}")

    # Without explicit id, primary livingproof-evaluator.json resolves cleanly.
    cfg_default = _write_config(tmp_path, ["force-inc-eval@1.2.3"], name="default.json")
    outcome_default = run_verification(cfg_default, tmp_path / "out_default")
    assert outcome_default.verdict == "PASS"
    run_default = json.loads(outcome_default.result_path.read_text(encoding="utf-8"))
    assert [e["id"] for e in run_default["evaluators"]] == ["force-inc"]

    # With explicit id (primary or secondary), only one matching descriptor is seen.
    cfg_primary_id = _write_config(
        tmp_path,
        [{"package": "force-inc-eval", "version": "1.2.3", "id": "force-inc"}],
        name="primary_id.json",
    )
    outcome_primary_id = run_verification(cfg_primary_id, tmp_path / "out_primary_id")
    assert outcome_primary_id.verdict == "PASS"

    cfg_alt_id = _write_config(
        tmp_path,
        [{"package": "force-inc-eval", "version": "1.2.3", "id": "force-inc-alt"}],
        name="alt_id.json",
    )
    outcome_alt_id = run_verification(cfg_alt_id, tmp_path / "out_alt_id")
    assert outcome_alt_id.verdict == "PASS"
    run_alt = json.loads(outcome_alt_id.result_path.read_text(encoding="utf-8"))
    assert [e["id"] for e in run_alt["evaluators"]] == ["force-inc-alt"]


def test_editable_force_include_divergent_or_checkout_duplicates_still_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)

    # 1. Divergent bytes between site-packages RECORD copy and editable checkout root must fail.
    divergent_repo = tmp_path / "divergent_repo"
    _write_eval_module(divergent_repo / "src", "div_eval")
    _write_json(
        site / "div_eval" / "livingproof-evaluator.json",
        _descriptor("div-old", "div_eval", package_name="div-eval"),
    )
    _write_json(
        divergent_repo / "livingproof-evaluator.json",
        _descriptor("div-new", "div_eval", package_name="div-eval"),
    )
    _create_dist_info(
        site,
        "div-eval",
        "1.0.0",
        ["div_eval/livingproof-evaluator.json,,"],
        direct_url={"dir_info": {"editable": True}, "url": divergent_repo.as_uri()},
        pth_files={"_div_eval.pth": "import _div_eval_finder\n"},
    )

    # 2. Genuine duplicate descriptors inside the editable checkout itself must still fail.
    dup_repo = tmp_path / "dup_edit_repo"
    _write_eval_module(dup_repo / "src", "dup_edit_eval")
    dup_desc = _descriptor("dup-edit", "dup_edit_eval", package_name="dup-edit-eval")
    _write_json(dup_repo / "livingproof-evaluator.json", dup_desc)
    _write_json(dup_repo / "src" / "dup_edit_eval" / "livingproof-evaluator.json", dup_desc)
    _write_json(site / "dup_edit_eval" / "livingproof-evaluator.json", dup_desc)
    _create_dist_info(
        site,
        "dup-edit-eval",
        "1.0.0",
        ["dup_edit_eval/livingproof-evaluator.json,,"],
        direct_url={"dir_info": {"editable": True}, "url": dup_repo.as_uri()},
        pth_files={"_dup_edit_eval.pth": "import _dup_edit_eval_finder\n"},
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    cfg_div = _write_config(tmp_path, ["div-eval@1.0.0"], name="div.json")
    with pytest.raises(
        VerificationExecutionError,
        match=r"provides multiple 'livingproof-evaluator\.json' descriptors \(div-new, div-old\)",
    ):
        run_verification(cfg_div, tmp_path / "out_div")

    cfg_dup = _write_config(tmp_path, ["dup-edit-eval@1.0.0"], name="dup.json")
    with pytest.raises(
        VerificationExecutionError,
        match=r"provides multiple 'livingproof-evaluator\.json' descriptors \(dup-edit, dup-edit\)",
    ):
        run_verification(cfg_dup, tmp_path / "out_dup")


def test_wheel_multi_descriptor_requires_id_and_ignores_examples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "eval_bundle")
    _write_json(
        site / "eval_bundle" / "descriptors" / "alpha-pass.json",
        _descriptor("alpha-pass", "eval_bundle", package_name="bundle-eval"),
    )
    _write_json(
        site / "eval_bundle" / "descriptors" / "alpha-fail.json",
        _descriptor("alpha-fail", "eval_bundle", package_name="bundle-eval"),
    )
    _write_json(
        site / "eval_bundle" / "descriptors" / "alpha-advisory.json",
        _descriptor("alpha-advisory", "eval_bundle", package_name="bundle-eval"),
    )
    _write_json(
        site / "eval_schema" / "examples" / "implementation" / "example-other.json",
        _descriptor("example-other", "other_pkg", package_name="someone-else"),
    )
    # Non-descriptor JSON asset should also be ignored cleanly
    _write_json(
        site / "eval_bundle" / "schema.json",
        {"$schema": "https://json-schema.org/draft/2020-12/schema"},
    )
    _create_dist_info(
        site,
        "bundle-eval",
        "1.4.0",
        [
            "eval_bundle/__init__.py,,",
            "eval_bundle/__main__.py,,",
            "eval_bundle/schema.json,,",
            "eval_bundle/descriptors/alpha-pass.json,,",
            "eval_bundle/descriptors/alpha-fail.json,,",
            "eval_bundle/descriptors/alpha-advisory.json,,",
            "eval_schema/examples/implementation/example-other.json,,",
        ],
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    out_ambiguous = tmp_path / "out_ambiguous"
    cfg_ambiguous = _write_config(
        tmp_path,
        [{"package": "bundle-eval", "version": "1.4.0"}],
        name="ambiguous.json",
    )
    res_ambiguous = CliRunner().invoke(
        verify, ["run", "--config", str(cfg_ambiguous), "--output", str(out_ambiguous)]
    )
    assert res_ambiguous.exit_code == 1
    assert "alpha-advisory, alpha-fail, alpha-pass" in res_ambiguous.output
    assert "specify 'id'" in res_ambiguous.output
    assert not out_ambiguous.exists()

    out_unknown_id = tmp_path / "out_unknown_id"
    cfg_unknown = _write_config(
        tmp_path,
        [{"package": "bundle-eval", "version": "1.4.0", "id": "missing-id"}],
        name="unknown_id.json",
    )
    res_unknown = CliRunner().invoke(
        verify, ["run", "--config", str(cfg_unknown), "--output", str(out_unknown_id)]
    )
    assert res_unknown.exit_code == 1
    assert "missing-id" in res_unknown.output
    assert "alpha-advisory, alpha-fail, alpha-pass" in res_unknown.output
    assert not out_unknown_id.exists()


def test_wheel_primary_descriptor_wins_without_id_when_secondary_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "combo_eval")
    _write_json(
        site / "combo_eval" / "livingproof-evaluator.json",
        _descriptor("combo-default", "combo_eval", package_name="combo-eval"),
    )
    _write_json(
        site / "combo_eval" / "variants" / "combo-strict.json",
        _descriptor("combo-strict", "combo_eval", package_name="combo-eval"),
    )
    _create_dist_info(
        site,
        "combo-eval",
        "2.0.0",
        [
            "combo_eval/__init__.py,,",
            "combo_eval/__main__.py,,",
            "combo_eval/livingproof-evaluator.json,,",
            "combo_eval/variants/combo-strict.json,,",
        ],
    )

    cfg_default = _write_config(
        tmp_path,
        [{"package": "combo-eval", "version": "2.0.0"}],
        name="default.json",
    )
    outcome_default = run_verification(cfg_default, tmp_path / "out_default")
    assert (
        json.loads(outcome_default.result_path.read_text(encoding="utf-8"))["evaluators"][0]["id"]
        == "combo-default"
    )

    cfg_variant = _write_config(
        tmp_path,
        [{"package": "combo-eval", "version": "2.0.0", "id": "combo-strict"}],
        name="variant.json",
    )
    outcome_variant = run_verification(cfg_variant, tmp_path / "out_variant")
    assert (
        json.loads(outcome_variant.result_path.read_text(encoding="utf-8"))["evaluators"][0]["id"]
        == "combo-strict"
    )


def test_package_ref_parity_with_descriptor_path_multi_evaluator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "eval_integrity", verdict="PASS")
    _write_eval_module(site, "eval_scenario", verdict="FAIL")

    desc_integrity = _write_json(
        site / "eval_integrity" / "livingproof-evaluator.json",
        _descriptor(
            "run-integrity",
            "eval_integrity",
            package_name="pkg-integrity",
            grading="none",
        ),
    )
    desc_scenario = _write_json(
        site / "eval_scenario" / "livingproof-evaluator.json",
        _descriptor(
            "scenario-checker",
            "eval_scenario",
            package_name="pkg-scenario",
            grading="robot",
            with_thresholds=True,
        ),
    )
    _create_dist_info(
        site,
        "pkg-integrity",
        "1.0.0",
        [
            "eval_integrity/__init__.py,,",
            "eval_integrity/__main__.py,,",
            "eval_integrity/livingproof-evaluator.json,,",
        ],
    )
    _create_dist_info(
        site,
        "pkg-scenario",
        "2.1.0",
        [
            "eval_scenario/__init__.py,,",
            "eval_scenario/__main__.py,,",
            "eval_scenario/livingproof-evaluator.json,,",
        ],
    )

    cfg_desc = _write_config(
        tmp_path,
        [
            {"descriptor": str(desc_integrity)},
            {"descriptor": str(desc_scenario)},
        ],
        name="desc.json",
        trial_name="parity-trial",
    )
    cfg_pkg = _write_config(
        tmp_path,
        [
            {"package": "pkg-integrity", "version": "1.0.0"},
            {"package": "pkg-scenario", "version": "2.1.0"},
        ],
        name="pkg.json",
        trial_name="parity-trial",
    )

    out_desc = run_verification(cfg_desc, tmp_path / "out_desc")
    out_pkg = run_verification(cfg_pkg, tmp_path / "out_pkg")
    assert out_desc.verdict == out_pkg.verdict == "FAIL"

    doc_desc = json.loads(out_desc.result_path.read_text(encoding="utf-8"))
    doc_pkg = json.loads(out_pkg.result_path.read_text(encoding="utf-8"))
    assert doc_desc["verdict"] == doc_pkg["verdict"]
    assert doc_desc["evaluators"] == doc_pkg["evaluators"]

    t_desc = json.loads(
        (
            out_desc.result_path.parent
            / "evaluators"
            / "scenario-checker"
            / "thresholds"
            / "thresholds.json"
        ).read_text(encoding="utf-8")
    )
    t_pkg = json.loads(
        (
            out_pkg.result_path.parent
            / "evaluators"
            / "scenario-checker"
            / "thresholds"
            / "thresholds.json"
        ).read_text(encoding="utf-8")
    )
    assert t_desc == t_pkg


def test_cli_evaluator_flag_overrides_package_ref_and_inline_with_package_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "inline_pkg_eval")

    override_desc = _write_json(
        tmp_path / "override.json",
        _descriptor("override-eval", "inline_pkg_eval", package_name="unused-pkg"),
    )
    cfg = _write_config(
        tmp_path,
        [{"package": "nonexistent-pkg", "version": "9.9.9"}],
    )
    out_cli = tmp_path / "out_cli"
    res = CliRunner().invoke(
        verify,
        ["run", "--config", str(cfg), "--output", str(out_cli), "--evaluator", str(override_desc)],
    )
    assert res.exit_code == 0, res.output
    run_jsons = list((out_cli / "runs").glob("*/run.json"))
    assert len(run_jsons) == 1
    assert (
        json.loads(run_jsons[0].read_text(encoding="utf-8"))["evaluators"][0]["id"]
        == "override-eval"
    )

    # Inline descriptor that includes implementation/2 "package": {"name": ...} object must keep working
    inline_cfg = _write_config(
        tmp_path,
        [_descriptor("inline-with-pkg-obj", "inline_pkg_eval", package_name="any-pkg")],
        name="inline.json",
    )
    outcome = run_verification(inline_cfg, tmp_path / "out_inline")
    assert outcome.verdict == "PASS"


def test_does_not_import_evaluator_package_on_descriptor_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "fail_import_pkg", fail_import=True)
    _write_json(
        site / "fail_import_pkg" / "livingproof-evaluator.json",
        _descriptor("fail-import-eval", "fail_import_pkg", package_name="fail-import-pkg"),
    )
    _create_dist_info(
        site,
        "fail-import-pkg",
        "1.0.0",
        [
            "fail_import_pkg/__init__.py,,",
            "fail_import_pkg/__main__.py,,",
            "fail_import_pkg/livingproof-evaluator.json,,",
        ],
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    # Fail on version mismatch AND via missing second evaluator so package module is resolved without import
    cfg = _write_config(
        tmp_path,
        [
            {"package": "fail-import-pkg", "version": "1.0.0"},
            {"package": "not-installed-eval", "version": "1.0.0"},
        ],
    )
    with pytest.raises(VerificationExecutionError, match="not-installed-eval"):
        run_verification(cfg, tmp_path / "out")
    assert "fail_import_pkg" not in sys.modules


def test_missing_package_version_mismatch_and_missing_descriptor_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "unbundled_eval")
    _create_dist_info(
        site,
        "unbundled-eval",
        "1.2.3",
        ["unbundled_eval/__init__.py,,", "unbundled_eval/__main__.py,,"],
    )

    # Even if source repo has livingproof-evaluator.json, non-editable direct_url.json must not bypass wheel
    non_editable_src = tmp_path / "non_editable_src"
    _write_json(
        non_editable_src / "livingproof-evaluator.json",
        _descriptor("non-edit", "unbundled_eval", package_name="non-edit-pkg"),
    )
    _create_dist_info(
        site,
        "non-edit-pkg",
        "1.0.0",
        [],
        direct_url={"dir_info": {}, "url": non_editable_src.as_uri()},
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    cases = [
        ([{"package": "missing-pkg", "version": "1.0.0"}], "not installed"),
        (
            [{"package": "unbundled-eval", "version": "9.9.9"}],
            "installed at version 1.2.3, not 9.9.9",
        ),
        ([{"package": "unbundled-eval", "version": "1.2.3"}], "livingproof-evaluator.json"),
        ([{"package": "non-edit-pkg", "version": "1.0.0"}], "livingproof-evaluator.json"),
    ]
    for idx, (evaluators, expected_msg) in enumerate(cases):
        out = tmp_path / f"out_{idx}"
        cfg = _write_config(tmp_path, evaluators, name=f"cfg_{idx}.json")
        res = CliRunner().invoke(verify, ["run", "--config", str(cfg), "--output", str(out)])
        assert res.exit_code == 1
        assert expected_msg in res.output
        assert not out.exists()


def test_security_corruption_duplicates_and_malformed_entry_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)

    # 1. Symlink escape outside site_packages
    outside = tmp_path / "outside_secret.json"
    _write_json(outside, _descriptor("escaped", "x", package_name="sym-pkg"))
    sym_pkg_dir = site / "sym_pkg"
    sym_pkg_dir.mkdir(parents=True)
    (sym_pkg_dir / "livingproof-evaluator.json").symlink_to(outside)
    _create_dist_info(site, "sym-pkg", "1.0.0", ["sym_pkg/livingproof-evaluator.json,,"])

    # 2. Corrupt primary livingproof-evaluator.json
    corrupt_dir = site / "corrupt_pkg"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "livingproof-evaluator.json").write_text("{not json", encoding="utf-8")
    _create_dist_info(site, "corrupt-pkg", "1.0.0", ["corrupt_pkg/livingproof-evaluator.json,,"])

    # 3. Package name mismatch in livingproof-evaluator.json
    _write_json(
        site / "mismatch_pkg" / "livingproof-evaluator.json",
        _descriptor("mismatch-id", "m", package_name="other-package"),
    )
    _create_dist_info(site, "mismatch-pkg", "1.0.0", ["mismatch_pkg/livingproof-evaluator.json,,"])

    # 4. Duplicate ID inside same wheel
    _write_json(
        site / "dup_pkg" / "a.json",
        _descriptor("dup-id", "m", package_name="dup-pkg"),
    )
    _write_json(
        site / "dup_pkg" / "b.json",
        _descriptor("dup-id", "m", package_name="dup-pkg"),
    )
    _create_dist_info(site, "dup-pkg", "1.0.0", ["dup_pkg/a.json,,", "dup_pkg/b.json,,"])

    # 5. Valid package + empty module package
    _write_json(
        site / "good_pkg" / "livingproof-evaluator.json",
        _descriptor("good-id", "good_pkg", package_name="good-pkg"),
    )
    _create_dist_info(site, "good-pkg", "1.0.0", ["good_pkg/livingproof-evaluator.json,,"])

    _write_json(
        site / "empty_mod_pkg" / "livingproof-evaluator.json",
        _descriptor("empty-mod", "   ", package_name="empty-mod-pkg"),
    )
    _create_dist_info(
        site, "empty-mod-pkg", "1.0.0", ["empty_mod_pkg/livingproof-evaluator.json,,"]
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    cases: list[tuple[list[Any], str]] = [
        ([{"package": "sym-pkg", "version": "1.0.0"}], "resolves outside the package directory"),
        ([{"package": "corrupt-pkg", "version": "1.0.0"}], "Invalid JSON"),
        ([{"package": "mismatch-pkg", "version": "1.0.0"}], "expected 'mismatch-pkg'"),
        (
            [{"package": "dup-pkg", "version": "1.0.0", "id": "dup-id"}],
            "matched multiple descriptors",
        ),
        (
            [
                {"package": "good-pkg", "version": "1.0.0"},
                {"package": "good-pkg", "version": "1.0.0"},
            ],
            "Duplicate evaluator id 'good-id'",
        ),
        ([{"package": "empty-mod-pkg", "version": "1.0.0"}], "requires entrypoint.module"),
        (["/some/path.json"], "must look like <package> or <package>@<version>"),
        (["bad name"], "must look like <package> or <package>@<version>"),
        (["good-pkg@"], "must look like <package> or <package>@<version>"),
        (["@1.0.0"], "must look like <package> or <package>@<version>"),
        ([{"package": "good-pkg", "version": None}], "requires a valid 'version'"),
        ([{"package": "good-pkg", "version": ""}], "requires a valid 'version'"),
        ([{"package": "good-pkg", "version": "bad/ver"}], "requires a valid 'version'"),
        ([{"package": "good-pkg@1.0.0", "version": "1.0.0"}], "cannot specify both"),
        (
            [{"package": "good-pkg", "version": "1.0.0", "descriptor": "a.json"}],
            "cannot specify both",
        ),
        ([{"package": "good-pkg", "version": "1.0.0", "ver": "1.0.0"}], "unsupported keys: ver"),
        ([{"package": 123, "version": "1.0.0"}], "non-empty distribution name"),
        ([{"package": "good-pkg", "version": "1.0.0", "id": ""}], "non-empty string"),
    ]
    for idx, (evaluators, expected_msg) in enumerate(cases):
        out = tmp_path / f"bad_out_{idx}"
        cfg = _write_config(tmp_path, evaluators, name=f"bad_{idx}.json")
        res = CliRunner().invoke(verify, ["run", "--config", str(cfg), "--output", str(out)])
        assert res.exit_code == 1, f"case {idx} output: {res.output}"
        assert expected_msg in res.output, f"case {idx}: {res.output}"
        assert not out.exists()


def test_unversioned_package_refs_resolve_and_record_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)

    _write_eval_module(site, "eval_bare", result_version=None)
    _write_eval_module(site, "eval_dict", result_version="2.5.0")
    _write_eval_module(site, "eval_multi")

    _write_json(
        site / "eval_bare" / "livingproof-evaluator.json",
        _descriptor("bare-eval", "eval_bare", package_name="livingproof-eval-bare"),
    )
    _write_json(
        site / "eval_dict" / "descriptors" / "only.json",
        _descriptor("dict-eval", "eval_dict", package_name="livingproof-eval-dict"),
    )
    _write_json(
        site / "eval_multi" / "livingproof-evaluator.json",
        _descriptor("multi-default", "eval_multi", package_name="combo-unver-eval"),
    )
    _write_json(
        site / "eval_multi" / "variants" / "strict.json",
        _descriptor("multi-strict", "eval_multi", package_name="combo-unver-eval"),
    )

    _create_dist_info(
        site,
        "livingproof-eval-bare",
        "2.4.0",
        [
            "eval_bare/__init__.py,,",
            "eval_bare/__main__.py,,",
            "eval_bare/livingproof-evaluator.json,,",
        ],
    )
    _create_dist_info(
        site,
        "livingproof-eval-dict",
        "2.5.0",
        [
            "eval_dict/__init__.py,,",
            "eval_dict/__main__.py,,",
            "eval_dict/descriptors/only.json,,",
        ],
    )
    _create_dist_info(
        site,
        "combo-unver-eval",
        "3.0.1",
        [
            "eval_multi/__init__.py,,",
            "eval_multi/__main__.py,,",
            "eval_multi/livingproof-evaluator.json,,",
            "eval_multi/variants/strict.json,,",
        ],
    )

    cfg = _write_config(
        tmp_path,
        [
            "livingproof-eval-bare",
            {"package": "livingproof-eval-dict"},
            {"package": "combo-unver-eval", "id": "multi-strict"},
        ],
    )
    outcome = run_verification(cfg, tmp_path / "results")
    assert outcome.verdict == "PASS"
    run_doc = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    assert [(e["id"], e["version"]) for e in run_doc["evaluators"]] == [
        ("bare-eval", "2.4.0"),
        ("dict-eval", "2.5.0"),
        ("multi-strict", "1.2.3"),
    ]
    recorded_pkgs = {
        pkg["distribution"]: pkg["version"] for pkg in run_doc["provenance"]["packages"]
    }
    assert recorded_pkgs["livingproof-eval-bare"] == "2.4.0"
    assert recorded_pkgs["livingproof-eval-dict"] == "2.5.0"


def test_unversioned_package_ref_missing_and_ambiguous_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    _install_site_packages(monkeypatch, site)
    _write_eval_module(site, "ambig_unver")
    _write_json(
        site / "ambig_unver" / "descriptors" / "one.json",
        _descriptor("one-eval", "ambig_unver", package_name="ambig-unver-pkg"),
    )
    _write_json(
        site / "ambig_unver" / "descriptors" / "two.json",
        _descriptor("two-eval", "ambig_unver", package_name="ambig-unver-pkg"),
    )
    _create_dist_info(
        site,
        "ambig-unver-pkg",
        "1.4.0",
        [
            "ambig_unver/__init__.py,,",
            "ambig_unver/__main__.py,,",
            "ambig_unver/descriptors/one.json,,",
            "ambig_unver/descriptors/two.json,,",
        ],
    )

    _forbid_robot_and_sim_calls(monkeypatch)
    cases: list[tuple[list[Any], str]] = [
        (["missing-unver-pkg"], "not installed"),
        ([{"package": "missing-unver-pkg"}], "not installed"),
        (["ambig-unver-pkg"], "specify 'id'"),
        ([{"package": "ambig-unver-pkg"}], "one-eval, two-eval"),
        ([{"package": "ambig-unver-pkg", "id": "unknown-id"}], "not found in package"),
    ]
    for idx, (evaluators, expected_msg) in enumerate(cases):
        out = tmp_path / f"unver_err_{idx}"
        cfg = _write_config(tmp_path, evaluators, name=f"unver_err_{idx}.json")
        res = CliRunner().invoke(verify, ["run", "--config", str(cfg), "--output", str(out)])
        assert res.exit_code == 1, f"case {idx} output: {res.output}"
        assert expected_msg in res.output, f"case {idx}: {res.output}"
        assert not out.exists()
