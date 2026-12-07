# SPDX-License-Identifier: Apache-2.0
"""Authenticate and stage exact immutable Verifier distributions for PyPI."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

REPO = "Living-Proof-Labs/livingproof-verifier"
RELEASE_WORKFLOW = ".github/workflows/release.yml"
STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
LAST_PRE_AUTOMATION = (8, 0, 0)
SHA = re.compile(r"[0-9a-f]{40}")
RUN = re.compile(r"[1-9][0-9]{0,19}")
REQUIRED_JOB_SUFFIXES = ("release", "publish")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def eligible(tag: str) -> bool:
    if len(tag) > 64:
        return False
    match = STABLE.fullmatch(tag)
    return bool(match and tuple(map(int, match.groups())) > LAST_PRE_AUTOMATION)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def api(path: str) -> dict:
    return json.loads(
        subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"], text=True, timeout=30)
    )


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, timeout=30).strip()


def authenticate(tag: str, source_sha: str, run_id: str) -> None:
    require(eligible(tag), f"Release tag {tag!r} is not eligible for automated PyPI publication")
    require(bool(SHA.fullmatch(source_sha)), f"Invalid source SHA: {source_sha!r}")
    require(bool(RUN.fullmatch(run_id)), f"Invalid release run ID: {run_id!r}")

    tagged_commit = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    require(tagged_commit == source_sha, f"Tag {tag} points to {tagged_commit}, not {source_sha}")

    run = api(f"actions/runs/{run_id}")
    require(
        str(run.get("id")) == run_id
        and run.get("path") == RELEASE_WORKFLOW
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("head_sha") == source_sha
        and run.get("head_repository", {}).get("full_name") == REPO,
        "Expected the exact first-party protected-main Release run",
    )

    jobs_payload = api(f"actions/runs/{run_id}/jobs")
    jobs = jobs_payload.get("jobs", [])
    for required in REQUIRED_JOB_SUFFIXES:
        matches = [
            job
            for job in jobs
            if job.get("name") == required or str(job.get("name", "")).endswith(f" / {required}")
        ]
        require(
            len(matches) == 1
            and matches[0].get("status") == "completed"
            and matches[0].get("conclusion") == "success"
            and matches[0].get("head_sha") == source_sha,
            f"Required release job {required!r} did not succeed for {source_sha}",
        )


def stage(release_json: Path, downloads: Path, output: Path, tag: str, source_sha: str) -> str:
    require(eligible(tag), f"Release tag {tag!r} is not eligible for automated PyPI publication")
    require(bool(SHA.fullmatch(source_sha)), f"Invalid source SHA: {source_sha!r}")

    version = tag.removeprefix("v")
    wheel_name = f"livingproof_verifier-{version}-py3-none-any.whl"
    source_name = f"livingproof_verifier-{version}.tar.gz"
    expected_names = {wheel_name, source_name, "SHA256SUMS"}

    actual_files = list(downloads.iterdir())
    require({p.name for p in actual_files} == expected_names, "Unexpected downloaded release files")
    require(
        all(p.is_file() and not p.is_symlink() for p in actual_files),
        "Downloaded release inputs must all be regular files",
    )

    release = json.loads(release_json.read_text(encoding="utf-8"))
    require(
        release.get("html_url") == f"https://github.com/{REPO}/releases/tag/{tag}"
        and not release.get("draft")
        and not release.get("prerelease"),
        "Expected a published non-draft release from this repository",
    )

    manifest_lines = (downloads / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assets_by_name = {
        asset["name"]: asset
        for asset in release.get("assets", [])
        if asset.get("state") == "uploaded"
    }

    output.mkdir(parents=True, exist_ok=True)
    checksum_lines: list[str] = []
    for name in (wheel_name, source_name):
        path = downloads / name
        digest = sha256_file(path)
        matching_manifest = [line for line in manifest_lines if line.split()[-1:] == [name]]
        require(
            matching_manifest == [f"{digest}  {name}"],
            f"Checksum mismatch in SHA256SUMS for {name}",
        )
        asset = assets_by_name.get(name)
        require(
            asset is not None and asset.get("digest") == f"sha256:{digest}",
            f"GitHub release asset digest mismatch for {name}",
        )
        shutil.copyfile(path, output / name)
        checksum_lines.append(f"{digest}  {name}\n")

    return "".join(checksum_lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("authenticate")
    stage_parser = sub.add_parser("stage")
    stage_parser.add_argument("--release-json", type=Path, required=True)
    stage_parser.add_argument("--downloads", type=Path, required=True)
    stage_parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "authenticate":
        authenticate(os.environ["TAG"], os.environ["SOURCE_SHA"], os.environ["RELEASE_RUN_ID"])
    elif args.command == "stage":
        checksums = stage(
            args.release_json,
            args.downloads,
            args.output,
            os.environ["TAG"],
            os.environ["SOURCE_SHA"],
        )
        if "GITHUB_OUTPUT" in os.environ:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                out.write(f"checksums<<VERIFIER_PYPI_SUMS\n{checksums}VERIFIER_PYPI_SUMS\n")


if __name__ == "__main__":
    main()
