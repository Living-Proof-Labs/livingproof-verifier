# SPDX-License-Identifier: Apache-2.0
"""The trial's world boundaries: the region a closed-loop trial is locked to (verifier#73).

The world contract (robot-capability-specs, world contract revision 0.5.0) declares
``boundaries``: ``vertices`` ([x, y], counterclockwise) and one ``edges`` entry per side, edge i
running from vertex i to vertex i + 1. The trial ends once the robot's base position,
projected on the floor, is no longer strictly inside the region. Reaching an edge counts.
The edge crossed is the first one the base step meets; a step ending on a vertex shared
by the exit edge and another edge counts for the exit, otherwise for the edge listed
first. Crossing the scenario's exit edge is ``mission-done``; any other edge, the entrance
included, or every edge when there is no exit, is ``left-world``. Only that end word is
recorded, never the edge name.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

EPS = 1e-9
MISSION_DONE = "mission-done"
LEFT_WORLD = "left-world"

# How the boundary check applied to a simulator trial (boundary-check.json "status").
CHECKED = "checked"
UNDECLARED = "undeclared"
NOT_APPLICABLE = "not-applicable"
# Why (boundary-check.json "reason"); null when the check ran.
NO_WORLD = "no-world"
OPEN_LOOP = "open-loop"
NO_WORLD_DOCUMENT = "no-world-document"
NO_BOUNDARIES = "no-boundaries"
INVALID_BOUNDARIES = "invalid-boundaries"


class PositionError(ValueError):
    """The simulator's observation has no usable ``base_pose.position`` to check."""


class StartError(ValueError):
    """The trial starts on or past a boundary edge, so it cannot be run (Rivet, #82 L2).

    A first position that is not strictly inside the region is an invalid start, not a robot
    result: whichever edge it is on or past, the exit or any other, the trial is an execution
    error instead of ending as ``mission-done`` or ``left-world``.
    """


@dataclass(frozen=True)
class Boundary:
    """A declared region: its vertices and the name of each edge, in order."""

    vertices: tuple[tuple[float, float], ...]
    names: tuple[str, ...]

    def edges(self) -> list[tuple[str, tuple[float, float], tuple[float, float]]]:
        n = len(self.vertices)
        return [(self.names[i], self.vertices[i], self.vertices[(i + 1) % n]) for i in range(n)]


@dataclass(frozen=True)
class BoundaryPlan:
    """How the check applies to this trial: the region and exit edge, or why it does not."""

    status: str
    reason: str | None = None
    boundary: Boundary | None = None
    exit: str | None = None

    def record(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason}


def plan_boundary(world: Any, *, closed_loop: bool, exit: str | None) -> BoundaryPlan:
    """Decide how the boundary check applies to a simulator trial.

    No world at all (a mock) is unchecked and recorded as not applicable, as is an open-loop
    trial, which the verifier cannot end early. A closed loop in a real world whose boundaries
    cannot be read is ``undeclared``, which makes the run INCONCLUSIVE: a world given only by
    ``id`` and ``version`` (the verifier has no reliable way to fetch the released world
    document, so it does not resolve one), a world document that declares no boundaries, or an
    invalid declaration.
    """
    if world is None:
        return BoundaryPlan(NOT_APPLICABLE, NO_WORLD)
    if not closed_loop:
        return BoundaryPlan(NOT_APPLICABLE, OPEN_LOOP)
    spec = world.get("spec") if isinstance(world, Mapping) else None
    if not isinstance(spec, Mapping):
        return BoundaryPlan(UNDECLARED, NO_WORLD_DOCUMENT)
    if "boundaries" not in spec:
        return BoundaryPlan(UNDECLARED, NO_BOUNDARIES)
    boundary = _boundary(spec["boundaries"])
    if boundary is None:
        return BoundaryPlan(UNDECLARED, INVALID_BOUNDARIES)
    return BoundaryPlan(CHECKED, None, boundary, exit if exit in boundary.names else None)


def _boundary(value: Any) -> Boundary | None:
    if not isinstance(value, Mapping):
        return None
    vertices, edges = value.get("vertices"), value.get("edges")
    if not isinstance(vertices, list) or not isinstance(edges, list):
        return None
    if len(vertices) < 3 or len(edges) != len(vertices):
        return None
    points = []
    for vertex in vertices:
        if not (isinstance(vertex, list) and len(vertex) == 2 and all(_finite(v) for v in vertex)):
            return None
        points.append((float(vertex[0]), float(vertex[1])))
    names = []
    for edge in edges:
        name = edge.get("name") if isinstance(edge, Mapping) else None
        if not isinstance(name, str) or not name:
            return None
        names.append(name)
    if len(set(names)) != len(names):
        return None
    return Boundary(tuple(points), tuple(names))


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def base_position(sensors: Any) -> tuple[float, float]:
    """The base position on the floor (x, y) from a simulator observation's values."""
    pose = sensors.get("base_pose") if isinstance(sensors, Mapping) else None
    position = pose.get("position") if isinstance(pose, Mapping) else None
    if not (isinstance(position, list) and len(position) >= 2):
        raise PositionError("the observation has no base_pose.position [x, y, z]")
    x, y = position[0], position[1]
    if not (_finite(x) and _finite(y)):
        raise PositionError("base_pose.position x and y must be finite numbers")
    return float(x), float(y)


def _nearest(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = (
        0.0
        if length2 == 0
        else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    )
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def strictly_inside(boundary: Boundary, p: tuple[float, float]) -> bool:
    """True when p is inside the region and not on any edge."""
    if any(_nearest(p, a, b) <= EPS for _, a, b in boundary.edges()):
        return False
    inside = False
    for _, (x0, y0), (x1, y1) in boundary.edges():
        if (y0 > p[1]) != (y1 > p[1]) and p[0] < x0 + (p[1] - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def crossed_edge(
    boundary: Boundary, p0: tuple[float, float], p1: tuple[float, float], exit: str | None
) -> str | None:
    """The edge the step p0 -> p1 leaves the region through, or None while p1 is inside."""
    if strictly_inside(boundary, p1):
        return None
    d = (p1[0] - p0[0], p1[1] - p0[1])
    best: tuple[float, str] | None = None
    for name, a, b in boundary.edges():
        e = (b[0] - a[0], b[1] - a[1])
        denom = d[0] * e[1] - d[1] * e[0]
        if abs(denom) <= EPS:
            if _nearest(p1, a, b) > EPS:
                continue
            t = 1.0
        else:
            w = (a[0] - p0[0], a[1] - p0[1])
            t = (w[0] * e[1] - w[1] * e[0]) / denom
            s = (w[0] * d[1] - w[1] * d[0]) / denom
            if t < -EPS or t > 1 + EPS or s < -EPS or s > 1 + EPS:
                continue
        best = _better(best, t, name, exit)
    if best is not None:
        return best[1]
    nearest: tuple[float, str] | None = None
    for name, a, b in boundary.edges():
        nearest = _better(nearest, _nearest(p1, a, b), name, exit)
    assert nearest is not None
    return nearest[1]


def _better(best, key: float, name: str, exit: str | None):
    if best is None or key < best[0] - EPS:
        return (key, name)
    if key <= best[0] + EPS and name == exit and best[1] != exit:
        return (min(key, best[0]), name)
    return best


def end_word(edge: str, exit: str | None) -> str:
    """``mission-done`` for the exit edge, ``left-world`` for any other edge."""
    return MISSION_DONE if exit is not None and edge == exit else LEFT_WORLD
