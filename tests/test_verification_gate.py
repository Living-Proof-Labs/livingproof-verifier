# SPDX-License-Identifier: Apache-2.0
"""The repository verification gate calls the shared action.

Branch protection and the merge queue require the check name
``Repository verification gate``. The job lists the same jobs in ``needs``
and in the action's ``required-jobs`` input, and it still runs for
``pull_request`` and ``merge_group``. These checks fail if the inline copy
of the gate returns, or if that name or job list changes.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/verify.yml"

GATE_JOB_ID = "verification-gate"
GATE_NAME = "Repository verification gate"
# The shared mock system test and its simulator evidence are required (#33): a failing
# mock run or a run without the mock simulator blocks the merge. So is the bounded
# closed-loop run and its evidence (#73).
SYSTEM_TEST_JOBS = [
    "system-test-mock",
    "system-test-sim-evidence",
    "system-test-bounded",
    "system-test-bounded-evidence",
    "system-test-config",
    "system-test-g1-profiles",
    "system-test-evaluator-packages",
    "system-test-world-catalog",
]
GATE_JOBS = ["verify", "manual", "release-candidate", *SYSTEM_TEST_JOBS]
GATE_ACTION = "Living-Proof-Labs/release-action/.github/actions/verification-gate"
GATE_INPUTS = ["needs", "required-jobs", "allowed-skips"]
ALLOWED_SKIPS = {
    "push": ["release-candidate"],
    "workflow_dispatch": ["release-candidate"],
    "merge_group": ["release-candidate"],
}
INLINE_MARKERS = (
    "NEEDS_JSON",
    "ALLOWED_SKIPS",
    "python3 - <<'PYTHON'",
    "for name, info in sorted(needs.items()):",
)
INLINE_JOB = """\
    name: Repository verification gate
    if: always()
    needs: [verify, release-candidate]
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    permissions: {}
    env:
      NEEDS_JSON: ${{ toJSON(needs) }}
      ALLOWED_SKIPS: '{"push": ["release-candidate"], "workflow_dispatch": ["release-candidate"], "merge_group": ["release-candidate"]}'
    steps:
      - name: Require complete verification evidence
        run: |
          python3 - <<'PYTHON'
          import json
          import os
          import sys

          event = os.environ["GITHUB_EVENT_NAME"]
          allowed_skips = set(json.loads(os.environ["ALLOWED_SKIPS"]).get(event, []))
          needs = json.loads(os.environ["NEEDS_JSON"])
          bad = []
          for name, info in sorted(needs.items()):
            result = info.get("result")
            if result == "success":
              continue
            if result == "skipped" and name in allowed_skips:
              continue
            bad.append(f"{name}={result}")
          if bad:
            print(f"Verification gate failed for {event}: {', '.join(bad)}", file=sys.stderr)
            sys.exit(1)
          print(f"Verification gate passed for {event}")
          PYTHON
"""


def _jobs(text: str) -> dict[str, str]:
    return {
        match.group("id"): match.group("body")
        for match in re.finditer(
            r"^  (?P<id>[A-Za-z0-9_-]+):\n(?P<body>(?:    .*\n| *\n)*)",
            text,
            re.MULTILINE,
        )
    }


def _value(body: str, key: str) -> str | None:
    match = re.search(rf"^    {re.escape(key)}: (.+)$", body, re.MULTILINE)
    if not match:
        return None
    return match.group(1).strip()


def _inputs(body: str) -> list[str]:
    return re.findall(r"^          ([A-Za-z0-9-]+):", body, re.MULTILINE)


def _input(body: str, name: str) -> str | None:
    match = re.search(rf"^          {re.escape(name)}: (.+)$", body, re.MULTILINE)
    if not match:
        return None
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _job_list(value: str | None) -> list[str] | None:
    if value is None:
        return None
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return [part for part in re.split(r"[\s,]+", value) if part]


def _on_block(text: str) -> str:
    match = re.search(r"^on:\n(?P<body>(?:  .*\n| *\n)*)", text, re.MULTILINE)
    if not match:
        return ""
    return match.group("body")


def workflow_gate_problems(text: str) -> list[str]:
    """Return stable problem codes for a verify workflow that drifted."""
    problems: list[str] = []

    def add(code: str) -> None:
        if code not in problems:
            problems.append(code)

    if any(marker in text for marker in INLINE_MARKERS):
        add("inline-gate")

    on_block = _on_block(text)
    has_events = re.search(r"^  pull_request:\s*$", on_block, re.MULTILINE) and re.search(
        r"^  merge_group:\s*$", on_block, re.MULTILINE
    )
    body = _jobs(text).get(GATE_JOB_ID)
    if not has_events or body is None or _value(body, "if") != "always()":
        add("events")

    names = re.findall(r"^    name: (.+)$", text, re.MULTILINE)
    if body is None or names.count(GATE_NAME) != 1 or _value(body, "name") != GATE_NAME:
        add("job-name")

    if body is None:
        add("job-list")
        add("inline-gate")
        return problems

    uses = [
        ref.partition("@")[0] for ref in re.findall(r"^        uses: (\S+).*$", body, re.MULTILINE)
    ]
    has_run = re.search(r"^        run:", body, re.MULTILINE) is not None
    needs_json = _input(body, "needs")
    raw_skips = _input(body, "allowed-skips")
    try:
        skips = json.loads(raw_skips) if raw_skips is not None else None
    except json.JSONDecodeError:
        skips = None
    if (
        uses != [GATE_ACTION]
        or has_run
        or _inputs(body) != GATE_INPUTS
        or needs_json != "${{ toJSON(needs) }}"
        or skips != ALLOWED_SKIPS
    ):
        add("inline-gate")

    gate_needs = _job_list(_value(body, "needs"))
    gate_required = _job_list(_input(body, "required-jobs"))
    if gate_needs != GATE_JOBS or gate_required != GATE_JOBS:
        add("job-list")

    jobs = _jobs(text)
    for job in SYSTEM_TEST_JOBS:
        if job not in jobs or job not in (gate_needs or []) or job not in (gate_required or []):
            add("system-test-not-required")
    return problems


def _replace_job(text: str, body: str) -> str:
    pattern = rf"^  {re.escape(GATE_JOB_ID)}:\n(?:    .*\n| *\n)*"
    updated, count = re.subn(
        pattern, f"  {GATE_JOB_ID}:\n{body}", text, count=1, flags=re.MULTILINE
    )
    if count != 1:
        raise AssertionError(f"could not replace {GATE_JOB_ID}")
    return updated


def _restore_inline_gate(text: str) -> str:
    return _replace_job(text, INLINE_JOB)


def _rename_gate_job(text: str) -> str:
    return text.replace(
        f"    name: {GATE_NAME}\n",
        "    name: Repository verification check\n",
        1,
    )


def _change_job_list(text: str) -> str:
    return text.replace(
        "          required-jobs: verify,manual,release-candidate,",
        "          required-jobs: verify,",
        1,
    )


def _drop_from_needs(job: str) -> Callable[[str], str]:
    def mutate(text: str) -> str:
        return re.sub(
            rf"^(    needs: \[verify, manual, release-candidate.*?), {re.escape(job)}(.*\])$",
            r"\1\2",
            text,
            count=1,
            flags=re.MULTILINE,
        )

    return mutate


def _drop_from_required_jobs(job: str) -> Callable[[str], str]:
    def mutate(text: str) -> str:
        return re.sub(
            rf"^(          required-jobs: verify,manual,release-candidate.*?),{re.escape(job)}",
            r"\1",
            text,
            count=1,
            flags=re.MULTILINE,
        )

    return mutate


def test_repository_verification_gate_uses_the_shared_action():
    problems = workflow_gate_problems(WORKFLOW.read_text(encoding="utf-8"))
    assert problems == []


@pytest.mark.parametrize("job", SYSTEM_TEST_JOBS)
def test_the_gate_requires_the_system_test_and_its_simulator_evidence(job: str):
    body = _jobs(WORKFLOW.read_text(encoding="utf-8"))[GATE_JOB_ID]
    assert job in (_job_list(_value(body, "needs")) or []), f"{job} is not in the gate's needs"
    assert job in (_job_list(_input(body, "required-jobs")) or []), (
        f"{job} is not in the gate's required-jobs"
    )


@pytest.mark.parametrize(
    ("mutate", "problem"),
    [
        pytest.param(_restore_inline_gate, "inline-gate", id="inline-gate"),
        pytest.param(_rename_gate_job, "job-name", id="job-name"),
        pytest.param(_change_job_list, "job-list", id="job-list"),
        *(
            pytest.param(mutate(job), "system-test-not-required", id=f"{name}-{job}")
            for job in SYSTEM_TEST_JOBS
            for name, mutate in (
                ("needs", _drop_from_needs),
                ("required-jobs", _drop_from_required_jobs),
            )
        ),
    ],
)
def test_reverted_verification_gate_is_rejected(mutate: Callable[[str], str], problem: str):
    text = WORKFLOW.read_text(encoding="utf-8")
    reverted = mutate(text)
    assert reverted != text
    problems = workflow_gate_problems(reverted)
    assert problem in problems
