# SPDX-License-Identifier: Apache-2.0
"""Verify the built repository manual: required pages, generated references and links."""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[3]
HTML = ROOT / "artifacts/manual/html"
CONFIG = json.loads((ROOT / "tools/manual/manual.json").read_text())

# Pages every manual must publish, whatever the repository kind.
COMMON_PAGES = (
    "index.html",
    "overview.html",
    "commands.html",
    "contracts.html",
    "tasks.html",
    "related.html",
    "docs/contribute.html",
    "version.html",
    "help.html",
    "LICENSE.html",
    "build.json",
    "assets/brand.css",
)
# The API page for Python packages, the inputs page for GitHub Actions.
KIND_PAGES = {"cli": ("api.html",), "action": ("inputs.html",)}
GENERATED = ("commands.html", "contracts.html", "tasks.html", "related.html")


def page(rel: str) -> str:
    return (HTML / rel).read_text()


def test_required_pages_and_metadata_exist() -> None:
    assert CONFIG["kind"] in KIND_PAGES, CONFIG["kind"]
    for rel in COMMON_PAGES + KIND_PAGES[CONFIG["kind"]]:
        assert (HTML / rel).is_file(), f"missing required manual page: {rel}"
    build = json.loads(page("build.json"))
    assert build["repository"] == CONFIG["repository"]
    assert len(build["source_commit"]) == 40
    assert build["generator"].startswith("zensical==")


def test_reference_pages_say_what_they_were_generated_from() -> None:
    for rel in GENERATED + KIND_PAGES[CONFIG["kind"]]:
        assert "Generated from" in page(rel), f"{rel} does not name its generated source"
    commands = page("commands.html")
    if CONFIG["kind"] == "cli":
        assert f"Usage: {CONFIG['program']}" in commands, "Commands page lacks real Click help"
    else:
        assert "<table>" in commands, "Commands page lacks the action steps table"
        assert "<table>" in page("inputs.html"), "Inputs page lacks the inputs table"


def test_related_manuals_are_linked_from_start_here_and_related_page() -> None:
    related = CONFIG["related"]
    assert len(related) >= 3, "manual.json must list the related manuals"
    for item in related:
        assert item["url"].startswith("https://docs.livingprooflabs.com/"), item
        for rel in ("index.html", "related.html"):
            assert f'href="{item["url"]}"' in page(rel), f"{rel} does not link {item['url']}"


def test_help_page_links_the_issue_tracker() -> None:
    issues = f"https://github.com/Living-Proof-Labs/{CONFIG['repository']}/issues"
    assert f'href="{issues}"' in page("help.html"), "Help page does not link the issues"


def test_every_local_link_resolves() -> None:
    pages = sorted(HTML.rglob("*.html"))
    assert len(pages) >= len(COMMON_PAGES) - 2
    broken = []
    for path in pages:
        rel = path.relative_to(HTML).as_posix()
        for match in re.finditer(r'(?:href|src)="([^"]+)"', path.read_text()):
            url = urlsplit(match[1])
            if url.scheme or url.netloc or not url.path:
                continue
            path_part = unquote(url.path)
            if path_part.startswith("/"):
                # Site-absolute links (404.html) must stay inside this manual's site_url.
                prefix = f"/{CONFIG['repository']}/"
                if not path_part.startswith(prefix):
                    broken.append(f"{rel} -> {match[1]}")
                    continue
                target = posixpath.normpath(path_part[len(prefix) :] or "index.html")
            else:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), path_part))
            resolved = HTML / target
            if resolved.is_dir():
                resolved = resolved / "index.html"
            if not resolved.exists():
                broken.append(f"{rel} -> {match[1]}")
    assert broken == [], f"broken local links: {broken}"
