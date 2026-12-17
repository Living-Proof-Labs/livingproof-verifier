# SPDX-License-Identifier: Apache-2.0
"""The automatic trial name, used when the configuration does not set ``trial.name``.

The name is ``<scenario>-<options>-<robot>-<sim>``, for example
``walk-hallway-playground-g1-mujoco``. It is the key reports group a case's run history by, so it is
a pure function of its inputs and carries no version: the scenario version is recorded on each run
as ``run.json`` ``scenario`` (``{id, version, sha256}``), and software versions as provenance.

Every part is slugged: lowercase, each run of characters other than ``[a-z0-9]`` becomes one ``-``,
and no leading or trailing ``-``. A part that is empty after slugging is left out.

- scenario: the scenario id, without its revision.
- options: the configuration profile name (``trial.configuration``), without a version.
- robot and sim: the id of the robot and the simulator, without their versions.
- ``x<hash>``: added when the configuration overrides what the scenario and profiles give, that
  is ``trial.duration_s``, ``trial.command`` or an explicit profile file. The hash is the first 8 hex
  digits of the SHA-256 of those values as canonical JSON, so equal overrides give the same name.
- ``-h<hash>``: a name longer than 64 characters is cut and ends in the first 8 hex digits of the
  SHA-256 of the full name, so the result is 64 characters or fewer.

Different inputs can still give the same name: slugging maps distinct spellings to one string, and
a 32-bit hash can collide. Runs with the same name share one history, so set ``trial.name`` when
that matters.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

MAX_NAME_LENGTH = 64
HASH_LENGTH = 8
OVERRIDE_PREFIX = "x"
CAP_PREFIX = "h"


def slug(value: str) -> str:
    """Lowercase ``value``, collapse every run of characters outside [a-z0-9] to ``-``, and trim."""
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def _id_of(reference: str | None) -> str:
    """The id of an ``<id>@<version>`` reference."""
    return (reference or "").split("@", 1)[0]


def default_trial_name(
    scenario: str,
    *,
    options: str | None = None,
    robot: str | None = None,
    sim: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> str:
    """The automatic trial name for these inputs. Raises ValueError when the scenario slugs to nothing."""
    scenario_part = slug(_id_of(scenario))
    if not scenario_part:
        raise ValueError("scenario has no id")
    parts = [scenario_part, slug(options or ""), slug(_id_of(robot)), slug(_id_of(sim))]
    if overrides:
        canonical = json.dumps(dict(overrides), sort_keys=True, separators=(",", ":"))
        parts.append(OVERRIDE_PREFIX + _short_hash(canonical))
    name = "-".join(part for part in parts if part)
    if len(name) > MAX_NAME_LENGTH:
        keep = MAX_NAME_LENGTH - len(CAP_PREFIX) - HASH_LENGTH - 1
        name = f"{name[:keep].rstrip('-')}-{CAP_PREFIX}{_short_hash(name)}"
    return name
