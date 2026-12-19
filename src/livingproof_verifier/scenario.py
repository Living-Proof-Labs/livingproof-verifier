# SPDX-License-Identifier: Apache-2.0
"""Resolve a scenario's limits, command and time limit from its spec, world and robot profiles.

A scenario reference is ``<id>@<revision>``, such as ``walk-hallway@0.1.0``. Its spec is the
scenario parameter file that robot-capability-specs publishes and that the
``livingproof-scenario-parameters`` package ships (``scenarios/<id>/parameters.json``). The spec
names the inputs it needs, each from the world document (either from an explicit
``trial.world.document`` path or from the installed ``livingproof-worlds`` package), the robot
profile or the configuration profile (either from explicit paths or from the installed robot
package named by ``trial.robot`` and ``trial.configuration``), and the rule that turns them into
limits. This module reads those documents, hands them to the package's own resolver and returns
what the run records. It does not download anything or substitute a document, and it holds no
formula of its own.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from livingproof_scenario_parameters import ScenarioParameterError, evaluate, read_inputs, resolve

SCENARIO_REF = re.compile(r"[a-z0-9-]+@[0-9]+\.[0-9]+\.[0-9]+")
# The document each input source is read from, as the trial configuration names it.
SOURCE_KEYS = {
    "world": "trial.world.document (or trial.world {id, version} with livingproof-worlds)",
    "robot-profile": "trial.robot_profile (or trial.robot with a robot package)",
    "configuration-profile": (
        "trial.configuration_profile (or trial.configuration with a robot package)"
    ),
}
# The robot's interface for a constant velocity command: [forward, sideways, turn rate].
VELOCITY_COMMAND = "velocity_command"


class ScenarioError(ValueError):
    """The scenario cannot be resolved from what the run was given."""


@dataclass(frozen=True)
class ResolvedScenario:
    """What a scenario's spec resolves to for one world, robot and configuration."""

    ref: str
    parameters: dict[str, Any]
    command: dict[str, Any]
    time_limit_s: float | None
    world: dict[str, str]
    exit: str | None = None
    start: str | None = None
    requires_scenario_supported: bool = False

    def record(self) -> dict[str, Any]:
        """The fields the run's evidence manifest gains: ``scenario``, ``parameters``, ``world``.

        They have the shapes of robot-capability-specs' run manifest: ``scenario`` is the
        reference, ``parameters`` maps each resolved name to a number, string or boolean, and
        ``world`` is the world document's id, version and sha256.
        """
        return {
            "scenario": self.ref,
            "parameters": dict(self.parameters),
            "world": dict(self.world),
        }


def _installed() -> list[str]:
    root = files("livingproof_scenario_parameters").joinpath("scenarios")
    found = [
        f"{entry.name}" for entry in root.iterdir() if entry.joinpath("parameters.json").is_file()
    ]
    return sorted(found)


def _scenario_dir(ref: str):
    """The installed scenario directory for ``ref``, once validated to hold ``parameters.json``."""
    if not isinstance(ref, str) or SCENARIO_REF.fullmatch(ref) is None:
        raise ScenarioError(
            f"scenario {ref!r} must look like <id>@<major.minor.patch>, such as walk-hallway@0.1.0"
        )
    name = ref.split("@", 1)[0]
    directory = files("livingproof_scenario_parameters").joinpath("scenarios", name)
    if not directory.joinpath("parameters.json").is_file():
        installed = ", ".join(_installed()) or "none"
        raise ScenarioError(f"unknown scenario {name!r}; installed scenarios: {installed}")
    return directory


def _spec_path(ref: str):
    """The installed scenario parameter file for ``ref``, once the reference is well formed."""
    return _scenario_dir(ref).joinpath("parameters.json")


def spec_bytes(ref: str) -> bytes:
    """The bytes of the scenario parameter file for ``ref``, as the installed package ships it."""
    return _spec_path(ref).read_bytes()


def description_bytes(ref: str) -> bytes | None:
    """The bytes of the scenario description file for ``ref``, or ``None`` if absent."""
    path = _scenario_dir(ref).joinpath("description.json")
    if not path.is_file():
        return None
    return path.read_bytes()


def load_spec(ref: str) -> dict[str, Any]:
    """The scenario parameter file for ``ref``, from the installed package."""
    spec = json.loads(_spec_path(ref).read_bytes())
    name, revision = ref.split("@", 1)
    have = spec.get("scenario", {}).get("revision")
    if have != revision:
        raise ScenarioError(
            f"scenario {name!r} is installed at revision {have}, not {revision}; "
            "the verifier does not look up or download another revision"
        )
    return spec


def _numeric_parameters(spec: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    """Each parameter that is a number, or one chosen by a category input, as it resolved.

    A parameter that is neither, such as a trial count, is not a resolved number and is not
    recorded. ``resolve`` has already refused a chosen parameter it cannot give.
    """
    values: dict[str, Any] = {}
    for name in spec["parameters"]:
        try:
            values[name] = evaluate({"parameter": name}, spec, inputs)
        except ScenarioParameterError:
            continue
    return values


def _command(spec: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    command = spec.get("command")
    if command is None:
        return {}
    if command.get("mode") != "constant":
        raise ScenarioError(f"scenario command mode {command.get('mode')!r} is not supported")
    values = [
        evaluate(command.get(key, 0), spec, inputs) for key in ("forward", "sideways", "turn_rate")
    ]
    return {VELOCITY_COMMAND: values}


def _is_finite_number(value: Any) -> bool:
    """True for plain ``int`` or finite ``float`` (excluding ``bool`` and ``IntEnum``)."""
    return type(value) in (int, float) and not (
        isinstance(value, float) and not math.isfinite(value)
    )


def _same_value(first: Any, second: Any) -> bool:
    """True when two resolved scenario values represent the same finite scalar."""
    if (isinstance(first, float) and not math.isfinite(first)) or (
        isinstance(second, float) and not math.isfinite(second)
    ):
        return False
    if _is_finite_number(first) and _is_finite_number(second):
        return first == second
    return type(first) is type(second) and first == second


def _is_identity_alias_limit(spec: dict[str, Any], name: str) -> bool:
    """True when ``limits[name]`` directly aliases ``parameters[name]`` with the same unit."""
    param_entry = spec.get("parameters", {}).get(name)
    limit_entry = spec.get("limits", {}).get(name)
    if not isinstance(param_entry, dict) or not isinstance(limit_entry, dict):
        return False
    return (
        limit_entry.get("expression") == {"parameter": name}
        and "unit" in param_entry
        and limit_entry.get("unit") == param_entry.get("unit")
    )


def _merge_resolved_parameters(
    ref: str,
    spec: dict[str, Any],
    parameters: dict[str, Any],
    resolved: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Flatten parameters, inputs, limits and preconditions for the run manifest.

    ``livingproof-scenario-parameters/0.2`` round-trip scenarios expose parameter-backed
    thresholds in ``limits`` under the same name (for example ``turn_tolerance_deg``).
    Accept a ``parameters``/``limits`` name reuse only when ``limits[name]`` is an identity
    alias (``{"parameter": name}`` with the same unit) and resolves to the same finite value.
    """
    flat: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for group_name, group in (
        ("parameters", parameters),
        ("inputs", resolved["inputs"]),
        ("limits", resolved["limits"]),
        ("preconditions", resolved["preconditions"]),
    ):
        for name, value in group.items():
            if name in flat:
                if group_name == "limits" and sources[name] == "parameters":
                    if not _is_identity_alias_limit(spec, name):
                        param_unit = spec.get("parameters", {}).get(name, {}).get("unit")
                        limit_unit = spec.get("limits", {}).get(name, {}).get("unit")
                        if param_unit != limit_unit:
                            raise ScenarioError(
                                f"scenario {ref} uses the name {name!r} twice with different "
                                f"units: parameters={param_unit!r}, limits={limit_unit!r} "
                                "(rename one entry or use matching units)"
                            )
                        raise ScenarioError(
                            f"scenario {ref} uses the name {name!r} twice (parameters and "
                            "limits); rename one entry or set the limit expression to "
                            f'{{"parameter": {name!r}}} with the same unit'
                        )
                    if (isinstance(flat[name], float) and not math.isfinite(flat[name])) or (
                        isinstance(value, float) and not math.isfinite(value)
                    ):
                        raise ScenarioError(
                            f"scenario {ref} uses the name {name!r} twice with non-finite "
                            f"values: parameters={flat[name]!r}, limits={value!r} "
                            "(use finite numbers)"
                        )
                    if _same_value(flat[name], value):
                        continue
                    raise ScenarioError(
                        f"scenario {ref} uses the name {name!r} twice with different values: "
                        f"parameters={flat[name]!r}, limits={value!r} "
                        "(rename one entry or ensure the alias limit matches its parameter)"
                    )
                raise ScenarioError(
                    f"scenario {ref} uses the name {name!r} twice "
                    f"({sources[name]} and {group_name}); rename one entry"
                )
            flat[name] = value
            sources[name] = group_name
    return flat


def resolve_scenario(
    ref: str,
    *,
    world: dict[str, Any] | None,
    robot_profile: dict[str, Any] | None,
    configuration_profile: dict[str, Any] | None,
) -> ResolvedScenario:
    """Resolve ``ref`` against the world document and the two profiles.

    ``world`` is ``{"spec": <world document>, "sha256": <hex>}``. A document the spec reads an
    input from, and the configuration did not supply, is an error that names the setting.
    """
    spec = load_spec(ref)
    wanted = spec["world"]
    document = world["spec"] if world is not None else None
    if document is not None and (
        document.get("id") != wanted["id"]
        or document.get("content_version") != wanted["content_version"]
    ):
        found = " ".join(
            str(document[key]) if document.get(key) is not None else f"(no {key})"
            for key in ("id", "content_version")
        )
        raise ScenarioError(
            f"scenario {ref} is for world {wanted['id']} {wanted['content_version']}, not {found}"
        )
    supplied = {
        "world": document,
        "robot-profile": robot_profile,
        "configuration-profile": configuration_profile,
    }
    for source in sorted({entry["source"] for entry in spec["inputs"].values()}):
        if supplied.get(source) is None:
            raise ScenarioError(f"scenario {ref} reads {source}; set {SOURCE_KEYS[source]}")
    try:
        raw = read_inputs(
            spec,
            {"world": document, "robot": robot_profile, "configuration": configuration_profile},
        )
        resolved = resolve(spec, raw)
        parameters = _numeric_parameters(spec, resolved["inputs"])
        command = _command(spec, resolved["inputs"])
    except ScenarioParameterError as exc:
        raise ScenarioError(f"scenario {ref} cannot be resolved: {exc}") from exc
    flat = _merge_resolved_parameters(ref, spec, parameters, resolved)
    return ResolvedScenario(
        ref=ref,
        parameters=flat,
        command=command,
        time_limit_s=resolved["limits"].get("time_limit"),
        world={
            "id": document["id"],
            "version": document["content_version"],
            "sha256": world["sha256"],
        },
        exit=_exit_place(spec),
        start=_start_place(spec),
        requires_scenario_supported=requires_scenario_supported(spec),
    )


def requires_scenario_supported(spec: dict[str, Any]) -> bool:
    """True when ``spec`` requires checking the robot manifest's ``scenarios`` declaration.

    Follows robot-capability-specs v2.3.0: applies when ``spec`` omits ``command`` or lists
    ``scenario_supported`` in ``preconditions``.
    """
    preconditions = spec.get("preconditions")
    if isinstance(preconditions, dict) and "scenario_supported" in preconditions:
        return True
    return spec.get("command") is None


def _start_place(spec: dict[str, Any]) -> str | None:
    """The spec's ``places.start``: the world pose place the robot starts the trial at."""
    places = spec.get("places")
    start = places.get("start") if isinstance(places, dict) else None
    return start if isinstance(start, str) and start else None


def _exit_place(spec: dict[str, Any]) -> str | None:
    """The spec's ``places.exit``: the world place, and boundary edge, that ends the trial."""
    places = spec.get("places")
    exit = places.get("exit") if isinstance(places, dict) else None
    return exit if isinstance(exit, str) and exit else None
