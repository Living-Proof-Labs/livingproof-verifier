# SPDX-License-Identifier: Apache-2.0
"""Isolate tests from GitHub Actions runner environment variables."""

import pytest


@pytest.fixture(autouse=True)
def _clear_github_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
