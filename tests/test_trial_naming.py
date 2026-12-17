# SPDX-License-Identifier: Apache-2.0
"""The automatic trial name: <scenario>-<options>-<robot>-<sim>, with no version in it (#90)."""

from __future__ import annotations

import re

import pytest

from livingproof_verifier.naming import MAX_NAME_LENGTH, default_trial_name, slug

SCENARIO = "walk-hallway@0.2.0"
PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def test_the_name_is_scenario_options_robot_sim():
    name = default_trial_name(SCENARIO, options="playground", robot="g1@5.0.12", sim="mujoco@9.3.7")
    assert name == "walk-hallway-playground-g1-mujoco"


def test_no_version_is_in_the_name():
    first = default_trial_name("walk-hallway@0.2.0", robot="g1@5.0.12", sim="mujoco@9.3.7")
    later = default_trial_name("walk-hallway@0.3.0", robot="g1@5.1.0", sim="mujoco@10.0.0")
    assert first == later == "walk-hallway-g1-mujoco"


def test_a_part_that_is_not_set_is_left_out():
    assert default_trial_name(SCENARIO) == "walk-hallway"
    assert default_trial_name(SCENARIO, sim="mujoco@1.0.0") == "walk-hallway-mujoco"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Walk Hallway", "walk-hallway"), ("--a__b..c--", "a-b-c"), ("é!", ""), ("A1", "a1")],
)
def test_slug_collapses_every_run_outside_a_to_z_and_0_to_9(raw, expected):
    assert slug(raw) == expected


def test_options_are_slugged_into_a_safe_path_part():
    name = default_trial_name(SCENARIO, options="Play Ground/../x", robot="g1", sim="mujoco")
    assert name == "walk-hallway-play-ground-x-g1-mujoco"
    assert PATTERN.fullmatch(name)


def test_overrides_add_a_stable_x_hash_that_changes_with_them():
    base = default_trial_name(SCENARIO, robot="g1", sim="mujoco")
    first = default_trial_name(SCENARIO, robot="g1", sim="mujoco", overrides={"duration_s": 5})
    again = default_trial_name(SCENARIO, robot="g1", sim="mujoco", overrides={"duration_s": 5})
    other = default_trial_name(SCENARIO, robot="g1", sim="mujoco", overrides={"duration_s": 6})
    assert re.fullmatch(rf"{re.escape(base)}-x[0-9a-f]{{8}}", first)
    assert first == again
    assert other != first
    assert default_trial_name(SCENARIO, robot="g1", sim="mujoco", overrides={}) == base


def test_override_hash_does_not_depend_on_key_order():
    one = default_trial_name(SCENARIO, overrides={"command": [1, 0, 0], "duration_s": 5})
    two = default_trial_name(SCENARIO, overrides={"duration_s": 5, "command": [1, 0, 0]})
    assert one == two


def test_a_long_name_is_cut_to_64_characters_and_ends_in_an_h_hash():
    robot = "a-very-long-robot-name-" + "x" * 40
    name = default_trial_name(SCENARIO, options="playground", robot=robot, sim="mujoco")
    assert len(name) <= MAX_NAME_LENGTH
    assert re.search(r"-h[0-9a-f]{8}$", name)
    assert PATTERN.fullmatch(name)
    other = default_trial_name(SCENARIO, options="playground", robot=robot + "y", sim="mujoco")
    assert other != name
    assert default_trial_name(SCENARIO, options="playground", robot=robot, sim="mujoco") == name


def test_a_name_of_exactly_64_characters_is_not_cut():
    scenario = "s" * 64
    assert default_trial_name(scenario) == scenario
    assert not re.search(r"-h[0-9a-f]{8}$", default_trial_name(scenario))


def test_a_scenario_with_no_id_is_refused():
    with pytest.raises(ValueError):
        default_trial_name("@0.2.0")
