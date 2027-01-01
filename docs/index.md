# Living Proof Verifier

Produces verification results and evidence.

## Scope

Run a configured robot trial, call its declared evaluators, and write each run as a
results run folder (`run.json` plus its files). No rendering, history, or CI
integration.

## Current limits

- Status: early. The `run` command works; the rest of the
  [repository overview](../README.md) is the design agreed on 2026-12-07 and is mostly
  not built yet.
- `--scenario ID@REVISION` (or `trial.scenario`) resolves the scenario's limits from its installed spec, the `trial.world` document (either an explicit `trial.world.document` path or `{"id", "version"}` resolved from the installed `livingproof-worlds` package), and the robot and configuration profiles (from the installed robot package named by `trial.robot` and `trial.configuration`, or from explicit `trial.robot_profile` and `trial.configuration_profile` paths), and records them in the run's evidence manifest (`scenario`, `parameters`, `world`). The spec's time limit and command are the defaults for `trial.duration_s` and `trial.command`. A missing configuration name or robot package, an unknown world id or version, or a scenario that cannot be resolved is exit 1 before any simulator is set up and writes no run folder.
- `--config packaged:<robot>/<scenario>` resolves a robot-owned verification configuration directly from the installed `livingproof.robot_scenarios` entry point (`livingproof-robot` 4.1.1 or later) without materializing a temporary file. Installed versions are filled for `trial.robot`, `trial.sim`, and any unversioned evaluator package entries; pass `--evaluator` (or `LIVINGPROOF_VERIFIER_EVALUATOR`) when the packaged configuration omits `evaluators`. Conflicting robot, simulator, scenario, or version values, missing entry points, invalid envelopes, and relative paths inside a packaged configuration exit `1` without writing a run folder. `provenance.config_ref` records `packaged:<robot>/<scenario>` and `provenance.config_sha256` hashes the canonical JSON of the resolved configuration. File-based `--config <path>` behavior is unchanged.
- `trial.name` is optional. Without it the trial is named `<scenario>-<options>-<robot>-<sim>` (for example `walk-hallway-playground-g1-mujoco`), slugged, with no version, and recorded as `run.json` `trial.name`; the scenario version is in `run.json` `scenario`. Overrides of `trial.duration_s`, `trial.command` or explicit profile files add `-x<hash>`, and a name over 64 characters ends in `-h<hash>`. Different inputs can collide on one name; set `trial.name` when that matters. No `trial.name` and no scenario is refused (`MissingScenarioError`, key `trial.scenario`, exit 1, no run folder). A configured name is kept unchanged.
- The evidence manifest is generated, not configured, and it is deprecated for removal: `run.json` is the run's manifest, and the verifier keeps writing the file only so the current evaluators keep working. Every run records one, with the `livingproof-hallway-evidence/2.0.0` format and an `id` equal to `trial.name`, plus the resolved scenario fields when there is a scenario. Config format `livingproof-verifier-config/2.0.0` refuses `trial.evidence_manifest`, so delete that key and the manifest file when moving a config from `1.0.0`.
- A run with a scenario copies the scenario spec to `scenario/parameters.json` (role `x-scenario-spec`) and, when present, its human-readable description to `scenario/description.json` (role `x-scenario-description`); a run that read a world document (from `trial.world.document` or installed `livingproof-worlds`, with a scenario or a simulator) copies it to `world/world.json` (role `x-world`). Each is listed in `run.json` with its sha256, which equals the sha256 of the catalog file used. `run.json` also names them as top-level `scenario` and `world` (`{id, version, sha256}`, livingproof-results 4.0.0 or later), each `sha256` equal to its copy's artifact entry. A world document without a non-empty string `id` and `content_version` is refused (`WorldDocumentError`, key `trial.world.document` or `trial.world`, exit 1, no run folder).
- A simulator run without a named scenario that runs a closed control loop (`trial.duration_s` with a controllable robot and controlled simulator) records a verifier-generated `scenario/description.json` (role `x-scenario-description`, format `livingproof-direct-command-description/0.1`) and `review-instructions/direct-command.md` (role `review-instructions`) summarizing the requested command (or empty command default), planned duration and control loop, world, robot, simulator, and how to review the evidence. It leaves `scenario/parameters.json` and top-level `run.json` `scenario` absent, invents no pass/fail criteria, and names no evaluator. Open-loop runs without a named scenario do not record this context because `trial.command` and `trial.duration_s` are not passed to the robot or simulator.
- `--robot-timeout` bounds each robot call (`capabilities()`, `observe()`, and, when the loop is closed, `model()` and `control()`). The default is 60 seconds and the maximum is 600. `SystemExit` from a robot call, or a call that exceeds the limit, is exit 1. `apply()` is not called.
- Configuration `evaluators` entries can reference installed packages (`{"package": "<name>"}` or `{"package": "<name>", "version": "<version>"}`, optionally with `"id"` when a package bundles multiple descriptors, or `"<package>"` / `"<package>@<version>"`), descriptor files (`{"descriptor": "<path>"}`), or inline descriptors. Packaged evaluators inspect installed metadata (`livingproof-evaluator.json` or a packaged implementation descriptor) without importing the package, and a missing package, version mismatch, missing descriptor, or ambiguous selection exits `1` before a trial runs.
- `--sim` (or `trial.sim` as `<id>@<version>`) and `--robot` (or `trial.robot` as `<id>@<version>`) select an installed simulator and robot, with built-in mocks referenced the same way (`mock@<version>`). Version references are checked against the installed package version before running (exit 1 on mismatch), and non-empty flags or environment variables override the config. `trial.world` may be
  `{id, version}`, resolved from the installed `livingproof-worlds` package (an
  unknown id or version exits 1 before any simulator method runs), or an explicit
  `document` path to a world file (relative to the config file, winning over the
  package). A resolved document is passed to the simulator as
  `{spec, sha256}` of the bytes that were read (plus `id` and `version` when named).
  A configured `id` or `version` must match the document's `id` and
  `content_version`. The verifier does not download a world, and it passes the same
  value to every simulator, including `mock`.
- `--installed-packages PATH` (or `LIVINGPROOF_VERIFIER_INSTALLED_PACKAGES`) reads the JSON output of `livingproof install --json` and records each installed distribution's `name`, `version`, `wheel` filename and verified `sha256` digest under `provenance.installed_packages` in `run.json` (`livingproof-results` 4.5.0 or later). When unset or empty, `provenance.installed_packages` is omitted. A missing, malformed, empty, duplicate, or legacy file with entries lacking `wheel` or `sha256` exits `1` before execution starts and writes no run folder.
- `run.json` records the robot as `provenance.robot` (`name`, plus `distribution`, `version` and `entry_point` of its `livingproof.robots` entry point when it is installed) and every installed `livingproof*` distribution as `provenance.packages` (`distribution`, `version`, `source`). `source` is `installed` for a distribution that `--installed-packages` reports or that carries `direct_url.json` (installed from a file, URL or directory), and `image` for every other one inside a livingproof image; outside an image every distribution is `installed`. These need `livingproof-results` 4.6.0 or later.
- `--github-output PATH` (or `GITHUB_OUTPUT`) appends `run_json`, `run_id`, and `verdict` as GitHub Actions step outputs whenever a run folder is written, including a started simulator trial that fails and is recorded as `ERROR` (exit `1`). Nothing is written when no run folder is recorded, and empty or whitespace-only values are unset.
- Live evaluators (`livingproof-evaluator-live/1`): an evaluator descriptor may declare an optional `live` object (`protocol`, `arguments`, and optional `can_end_trial`, allowed only for `grading: "robot"` evaluators). On closed-loop simulator trials, live evaluators run as separate processes receiving `begin`, per-tick `step`, and `end` JSON Lines through an unbounded non-blocking queue so a slow monitor never delays control ticks. When `trial.end_on_settled` is true (the default), a settled `FAIL` from a `can_end_trial` evaluator ends the trial early with `EndTrial("verdict-settled")` on a later control tick (boundary crossings still take precedence on the same tick; settled `PASS` never ends the trial in v1). After the trial, the verifier replays each live evaluator against the recorded evidence, writes `live.json` (role `live-record`) recording every `status`/`settled` message, `highest_processed_tick`, `trigger_tick`, `effective_tick`, and `delivered_ticks`, and checks live-vs-replay agreement. Missing observations while `open` are never a `PASS`. On any disagreement, both raw outputs are kept, `evaluator-nondeterminism` is recorded in `live.json`, and that evaluator contributes `INCONCLUSIVE` to the verdict fold (leaving separate trustworthy findings distinct).

## First useful action

Run one configured trial and write its run folder under `results/`:

```sh
livingproof verifier run --config verifier.json --output results/
```

Every command and option is on the [Commands](../commands.md) page. What the
verifier writes is on [Contracts](../contracts.md).

## Versioned reports

Each release with an available `catalog-offline-report` artifact publishes
the offline catalog demo report at
[Reports by version](https://docs.livingprooflabs.com/livingproof-verifier/reports/),
with stable per-version links (while retained) at
`/livingproof-verifier/reports/<version>/index.html#run=<uuid>` alongside the
rolling overlay at `/livingproof-verifier/docs/reports/`. Earlier versions are
carried forward from the live site using the default retention limit of 10
unprotected versions and the 950 MB site size guard. Releases without that
artifact and pull request preview deployments preserve the published versioned
reports directory.

Retained versioned release reports:
[v20.24.1](https://docs.livingprooflabs.com/livingproof-verifier/reports/20.24.1/index.html)
(published by [Release run 52978873986](https://github.com/Living-Proof-Labs/livingproof-verifier/actions/runs/52978873986),
which replaced the initial `v20.24.0` bootstrap before carry-forward was enabled)
and
[v20.25.0](https://docs.livingprooflabs.com/livingproof-verifier/reports/20.25.0/index.html)
(published by [Release run 52979674574](https://github.com/Living-Proof-Labs/livingproof-verifier/actions/runs/52979674574)
with `previous-site` carry-forward enabled).

- [Documentation home](https://docs.livingprooflabs.com/)
- [Repository overview](../README.md)
- [Contribute](contribute.md)
- [Help](../help.md)
