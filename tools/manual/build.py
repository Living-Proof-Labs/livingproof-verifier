# SPDX-License-Identifier: Apache-2.0
"""Render repository Markdown and Task reference into a Zensical manual."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import urllib.request
from importlib.metadata import version as installed_version
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "artifacts/manual"
REPO_NAME = "livingproof-verifier"
REPO_URL = f"https://github.com/Living-Proof-Labs/{REPO_NAME}"
SITE_TITLE = "Living Proof Verifier"


def run(*args: str) -> str:
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def load_brand_css() -> bytes:
    lock = json.loads((ROOT / "docs-brand.lock.json").read_text())
    expected = lock["sha256"]
    local = ROOT.parent / "collaboration-guidelines" / lock["path"]
    if local.exists():
        data = local.read_bytes()
        if hashlib.sha256(data).hexdigest() == expected:
            return data
    url = f"https://raw.githubusercontent.com/{lock['repository']}/{lock['commit']}/{lock['path']}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        data = resp.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f"brand.css sha256 mismatch: {actual} != {expected}")
    return data


def render_tasks() -> str:
    if not (ROOT / "Taskfile.yml").exists():
        return "# Tasks\n\nNo `Taskfile.yml` is configured in this repository.\n"
    raw = run("task", "--list", "--json")
    tasks = json.loads(raw).get("tasks", [])
    lines = [
        "# Tasks",
        "",
        "Generated from `Taskfile.yml` using `task --list --json`.",
        "",
        "| Task | Description |",
        "| --- | --- |",
    ]
    for item in tasks:
        name = item.get("name", "")
        desc = (item.get("desc") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `{name}` | {desc} |")
    lines.append("")
    return "\n".join(lines)


def build() -> None:
    commit = os.environ.get("SOURCE_COMMIT") or run("git", "rev-parse", "HEAD")
    dirty = bool(run("git", "status", "--porcelain"))
    version = os.environ.get("MANUAL_VERSION") or None
    edition = "release" if version else "development"
    docs_label = f"Docs: v{version}" if version else "Docs: development"

    source = OUT / "source"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)

    paths = ["README.md"]
    if (ROOT / "AGENTS.md").exists():
        paths.append("AGENTS.md")
    if (ROOT / "LICENSE").exists():
        paths.append("LICENSE")
    paths += [str(p.relative_to(ROOT)) for p in sorted((ROOT / "docs").glob("*.md"))]

    mapping = {p: p for p in paths}
    mapping["README.md"] = "overview.md"
    mapping["docs/index.md"] = "index.md"
    if "LICENSE" in mapping:
        mapping["LICENSE"] = "LICENSE.md"

    record = {
        "repository": REPO_NAME,
        "source_commit": commit,
        "source_dirty": dirty,
        "version": version,
        "edition": edition,
        "docs_label": docs_label,
        "generator": "zensical==" + installed_version("zensical"),
        "sources": {},
    }

    for path, destination in mapping.items():
        text = (ROOT / path).read_text()
        record["sources"][path] = hashlib.sha256(text.encode()).hexdigest()

        def rewrite(match: re.Match[str], path: str = path, destination: str = destination) -> str:
            target = match[1]
            url = urlsplit(target)
            if url.scheme or url.netloc or not url.path or url.path.startswith("/"):
                return match[0]
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), url.path))
            if resolved in mapping:
                relative = posixpath.relpath(
                    mapping[resolved], posixpath.dirname(destination) or "."
                )
                return "](" + urlunsplit(("", "", relative, url.query, url.fragment)) + ")"
            return (
                "]("
                + REPO_URL
                + "/blob/"
                + commit
                + "/"
                + resolved
                + (("#" + url.fragment) if url.fragment else "")
                + ")"
            )

        rendered = re.sub(r"\]\(([^)\s]+)\)", rewrite, text)
        dest_file = source / destination
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(rendered)

    (source / "tasks.md").write_text(render_tasks())
    (source / "version.md").write_text(
        "\n".join(
            [
                "# Version and source",
                "",
                f"- Repository: [{REPO_NAME}]({REPO_URL})",
                f"- Source commit: `{commit}`",
                f"- Edition: `{edition}` ({docs_label})",
                f"- Generator: `{record['generator']}`",
                "",
            ]
        )
    )

    assets = source / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "brand.css").write_bytes(load_brand_css())

    mkdocs_yml = (ROOT / "tools/manual/mkdocs.yml").read_text()
    if "LICENSE" not in mapping:
        mkdocs_yml = mkdocs_yml.replace("  - License: LICENSE.md\n", "")
    config_file = OUT / "mkdocs.yml"
    config_file.write_text(mkdocs_yml)

    html = OUT / "html"
    if html.exists():
        shutil.rmtree(html)

    zensical_bin = Path(sys.executable).parent / "zensical"
    subprocess.run(
        [
            str(zensical_bin),
            "build",
            "-f",
            str(config_file),
            "--clean",
        ],
        cwd=OUT,
        check=True,
    )
    site_dir = OUT / "site"
    if site_dir.exists() and not html.exists():
        site_dir.rename(html)
    (html / "build.json").write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    build()
