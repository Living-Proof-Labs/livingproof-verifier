# Scenario test fixtures

Byte copies, used as the world and robot documents of the scenario tests:

- `hallway-open.json`: `.github/livingproof/hallway-open.json` in
  [verification-report-template](https://github.com/Living-Proof-Labs/verification-report-template)
  at `e6cf73d0f25dfb76586fc61f3a8abe68b2172a57`.
- `robot-profile.json` and `configuration-profile.json`: `robot.json` and
  `configurations/playground.json` in
  [livingproof-unitree-g1](https://github.com/Living-Proof-Labs/livingproof-unitree-g1)
  at `599b98a8b19219032e5a2ca79522de121b3dc056`.

The scenario spec itself is not copied: the tests read the one the installed
`livingproof-scenario-parameters` package ships.
