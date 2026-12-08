# SPDX-License-Identifier: Apache-2.0
"""Verify the built boilerplate repository manual."""

from __future__ import annotations

import json
import re
from pathlib import Path

HTML = Path(__file__).resolve().parents[3] / "artifacts/manual/html"


def test_required_pages_and_metadata_exist() -> None:
    for rel in (
        "index.html",
        "overview.html",
        "tasks.html",
        "docs/contribute.html",
        "version.html",
        "build.json",
        "assets/brand.css",
    ):
        assert (HTML / rel).is_file(), f"missing {rel}"
    build = json.loads((HTML / "build.json").read_text())
    assert len(build["source_commit"]) == 40
    assert build["generator"].startswith("zensical==")


def test_index_links_resolve() -> None:
    text = (HTML / "index.html").read_text()
    for match in re.finditer(r'href="([^"]+)"', text):
        href = match.group(1)
        if href.startswith(("http://", "https://", "#", "mailto:")):
            continue
        target = href.split("#", 1)[0]
        if not target:
            continue
        assert (HTML / target).exists(), f"broken local link in index.html: {href}"
