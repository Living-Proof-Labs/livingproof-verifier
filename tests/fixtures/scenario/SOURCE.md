# Scenario test fixtures

Byte copies, used as the world and robot documents of the scenario tests:

- `hallway-open.json`: `worlds/hallway-open/0.2.0/world.json` in
  [livingproof-worlds](https://github.com/Living-Proof-Labs/livingproof-worlds) at its
  `v2.0.0` release (`c8dc39c0855119acb9571772ed76d940c6829729`): the bounded world
  that `walk-hallway` 0.2.0 names.
- `robot-profile.json` and `configuration-profile.json`: `robot.json` and
  `configurations/playground.json` in
  [livingproof-unitree-g1](https://github.com/Living-Proof-Labs/livingproof-unitree-g1)
  at `599b98a8b19219032e5a2ca79522de121b3dc056`.

The scenario spec itself is not copied: the tests read the one the installed
`livingproof-scenario-parameters` package ships.
