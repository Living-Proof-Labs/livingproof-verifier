# SPDX-License-Identifier: Apache-2.0
"""Check that the shared system-test.yml pin and its comment agree (#33).

``verify.yml`` pins ``Living-Proof-Labs/livingproof/.github/workflows/system-test.yml`` to a
full SHA followed by a comment, in each job that calls it. Every pin's comment must name what
that SHA is:

- ``# vX.Y.Z``: a livingproof release at or after v4.8.3, the first whose system-test.yml
  works for an external caller (livingproof PR 308). The tag must be recorded in
  ``RELEASED_PINS`` with that SHA, and with ``--resolve-tags`` it is also looked up through
  the GitHub API (annotated tags are peeled) and must point at the SHA.
- anything else: the SHA must be listed in ``UNRELEASED_PINS`` with exactly that comment,
  and the job must carry the ``UNRELEASED PIN`` re-pin note.

``check_workflow_pin.py [--workflow PATH] [--resolve-tags]`` prints the problems and
exits 1 if there are any. ``GH_TOKEN`` is used for the API when set.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/verify.yml"
REPO = "Living-Proof-Labs/livingproof"
SYSTEM_TEST = f"{REPO}/.github/workflows/system-test.yml"
FLOOR = (4, 8, 3)
# Unreleased livingproof commits allowed as a pin, with the comment that must follow them.
# Each is reviewed against livingproof history; drop the entry once a release replaces it.
UNRELEASED_PINS: dict[str, str] = {}
# livingproof release tags and the commit each was checked to point at. Add the new tag
# here when re-pinning; CI's --resolve-tags confirms it against GitHub.
RELEASED_PINS = {
    "v4.8.3": "eeba94c8e942e598d8068298e3e3aa099e013594",
    "v7.0.0": "8c33a7974d6ddfff5117b1efe127df5ee7bbac42",
    "v12.1.0": "66dee0105b8c3771986cff7756ff4edf3713a8ee",
    "v13.0.0": "a92f3af2d40b98b1242aec4799b561e0cd83a4d2",
    "v15.1.0": "30bd1c0a8a7ef37f4bbb1ea77050750fc31d4057",
}

Resolver = Callable[[str], str]


def pin_lines(text: str) -> list[tuple[str, str, str]]:
    """Return ``(sha, comment, job_text)`` for each system-test.yml pin, in file order."""
    found = list(re.finditer(rf"^    uses: {re.escape(SYSTEM_TEST)}@(.+)$", text, re.MULTILINE))
    if not found:
        raise ValueError(f"expected a {SYSTEM_TEST} pin, found none")
    pins = []
    for match in found:
        ref, _, comment = match.group(1).partition(" # ")
        heads = list(re.finditer(r"^  \S", text[: match.start()], re.MULTILINE))
        start = heads[-1].start() if heads else 0
        end = re.search(r"^  \S", text[match.end() :], re.MULTILINE)
        job = text[start : match.end() + (end.start() if end else len(text))]
        pins.append((ref.strip(), comment.strip(), job))
    return pins


def pin_problems(text: str, resolve: Resolver | None = None) -> list[str]:
    """The problems of every system-test.yml pin in ``text``; each caller is checked."""
    try:
        pins = pin_lines(text)
    except ValueError as exc:
        return [str(exc)]
    return [
        problem
        for sha, comment, job in pins
        for problem in _pin_problems(sha, comment, job, resolve)
    ]


def _pin_problems(sha: str, comment: str, job: str, resolve: Resolver | None) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return [f"system-test.yml is pinned to {sha!r}, not a full SHA"]
    release = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", comment)
    if release:
        problems = []
        if tuple(map(int, release.groups())) < FLOOR:
            problems.append(f"{comment} is older than v{'.'.join(map(str, FLOOR))}")
        recorded = RELEASED_PINS.get(comment)
        if recorded is None:
            problems.append(f"{comment} is not a recorded release in RELEASED_PINS")
        elif recorded != sha:
            problems.append(f"{comment} is recorded as {recorded}, not {sha}")
        if resolve is not None:
            try:
                tagged = resolve(comment)
            except Exception as exc:  # noqa: BLE001 - report any lookup failure as a problem
                problems.append(f"cannot resolve {REPO} tag {comment}: {exc}")
            else:
                if tagged != sha:
                    problems.append(
                        f"{comment} is {tagged}, but system-test.yml is pinned to {sha}"
                    )
        return problems
    expected = UNRELEASED_PINS.get(sha)
    if expected is None:
        return [f"{sha} is not a recorded unreleased pin and has no # vX.Y.Z comment"]
    problems = []
    if comment != expected:
        problems.append(f"{sha} must be commented {expected!r}, not {comment!r}")
    if "UNRELEASED PIN" not in job or "Re-pin to the v4.8.3" not in job:
        problems.append("an unreleased pin needs the UNRELEASED PIN re-pin note")
    return problems


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def resolve_tag(tag: str, get: Callable[[str], dict] = _get) -> str:
    """Return the commit SHA a livingproof tag points at, peeling annotated tags."""
    obj = get(f"https://api.github.com/repos/{REPO}/git/ref/tags/{tag}")["object"]
    while obj["type"] == "tag":
        obj = get(f"https://api.github.com/repos/{REPO}/git/tags/{obj['sha']}")["object"]
    if obj["type"] != "commit":
        raise ValueError(f"{tag} points at a {obj['type']}, not a commit")
    return obj["sha"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", type=Path, default=WORKFLOW)
    parser.add_argument("--resolve-tags", action="store_true")
    args = parser.parse_args(argv)
    text = args.workflow.read_text(encoding="utf-8")
    problems = pin_problems(text, resolve_tag if args.resolve_tags else None)
    for problem in problems:
        print(f"system-test.yml pin: {problem}", file=sys.stderr)
    if not problems:
        for sha, comment, _ in pin_lines(text):
            print(f"system-test.yml pin {sha} # {comment} agrees")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
