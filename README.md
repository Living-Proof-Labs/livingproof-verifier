# livingproof-verifier

Status: early. The `run` command under Usage works; the rest of this page is the design agreed on 2026-12-07 and is mostly not built yet.

## Usage

```bash
livingproof verifier run --config verifier.json --output results/
```

The same command is available standalone as `livingproof-verifier run`. `--config` is the encouraged way to configure a run, and `--output` is the results folder: each run is written as `runs/<id>/` (a `run.json` plus its files) and the derived `index.json` is updated. Inline flags win over the config file: `--evaluator PATH` (repeatable) replaces the config's evaluators. `--robot NAME` resolves an installed robot through livingproof-robot's `load_robot` (`mock` is built in), drives it through that contract, and records what `observe()` returns as an MCAP `observation` artifact per trial, listed in `run.json`. When a robot runs, `run.json` records its name in `provenance.robot`. `--scenario ID@REVISION` (or `trial.scenario` in the config) resolves a scenario's limits and records them in the run's evidence (see Scenario below).

`--robot-timeout SECONDS` (environment variable `LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT`) is the robot call timeout. The default is 60 seconds and the maximum is 600. Each of `capabilities()`, `observe()`, and, when the loop is closed, `model()` and `control()` must return within that many seconds. A call that raises `SystemExit`, or that is still running when the limit is reached, exits 1 with a message naming the robot and the call, and writes no run folder, except for `control()` in a closed loop, whose trial is recorded as ERROR (see Closed loop). The same bound applies when the value is set with the environment variable. A flag beats its environment variable. `apply()` is not called.

`--sim NAME` runs the trial in an installed simulator, resolved through livingproof-sim's `load_sim` (`mock` is built in). It is optional with no default, works with or without `--robot`, and an empty value means no simulator. The verifier never imports a concrete simulator and never hands the simulator to the robot or the robot to the simulator. With `--sim`, a trial runs in this order: the robot and simulator are resolved (a failure is exit `1` before anything is written); `setup({"trial": <trial name>, "world": <the world value below, or null>, "robot": <robot name or null>})`; the robot is driven as above; `run({"name": <trial name>})`; and `stop()`, which is always called, even when `setup`, the robot or `run` fails. The simulator's observations are recorded as one MCAP `observation` artifact at `trials/<trial>/observation/sim-observations.mcap` (topic `/sim/observation`, schema `livingproof.SimulationObservation`, one message `{step, time_s, values}` per observation), beside the robot's `observations.mcap`. `run.json` then has `provenance.simulator`: `{"name", "distribution", "version", "entry_point"}`, from livingproof-sim's `describe_sim`. The configured evidence manifest is the plan input. The copy recorded in the run keeps that document's other fields and replaces `plan.trials.count`, `trials.count` and `trials.results` with a top-level `trial` object: `name` is the same name as `run.json` `trial.name`, `path` is `trials/<name>/trial.json` beside the manifest, and `sha256` is the digest of that file. Every simulator trial sets `trial.outcome` to the robot-capability-specs run manifest result: `PASS` when the trial ran as planned (a completed closed loop, or an open-loop `run` that returned), `FAIL` for a closed-loop mission failure (an evaluator stop during the trial), and `ERROR` when the trial could not run as planned (`ERROR` is a test-system status, never a robot grade). **`trial.outcome` says how the trial executed, not how the run was graded.** A trial `PASS` does not mean the run passed: the evaluators still grade the trial afterwards, and `run.json` `verdict` is the run's overall result. A completed trial whose evaluators grade it FAIL has `trial.outcome` `PASS` and verdict `FAIL`. A completed closed loop writes the file as an object with `end` `time_limit` and the simulator observations (`step`, `time_s`, `values`): the trial ran for its planned `trial.duration_s`. Every other simulator trial (open loop, mission failure, execution error) writes the observations as a list, with no `end`. Once `run` or `run_with_robot` has been called the trial has started, and a trial that started is always recorded: if `run` raises or does not return a list of `SimulationObservation`, the closed loop fails (see Closed loop), or `stop()` fails afterwards, the verifier still exits `1` but writes the run folder with verdict INCONCLUSIVE (never FAIL), `trial.outcome` `ERROR`, no evaluator run, and `stop.json` (role `stop-record`) holding livingproof-sim's `execution-error` record with the error (`planned_steps` and `control_calls` are `0` and `stop` is null for an open loop). The exit `1` message ends by naming that `run.json`. A `setup` or robot failure before the trial starts writes nothing. Evaluators receive this recorded manifest. The configured file on disk is not changed. Without `--sim` there is no `provenance.simulator`, no simulator artifact, and the run records the configured manifest unchanged.

The config's optional `trial.world` is one of two objects, and it is ignored without `--sim`. `{"id": "<non-empty string>", "version": "<non-empty string>"}` is checked and passed to `setup` unchanged. That is what a simulator that only needs the world's name receives, including the built-in `mock`, so an existing mock run that sets only those two fields behaves as it does today. `{"document": "<path>"}` supplies the world document itself. The path is relative to the config file, the same way as `trial.evidence_manifest` and the other configured paths, or it is absolute. The verifier reads that file and passes `{"spec": <parsed JSON object>, "sha256": "<hex>"}`, where `sha256` is the SHA-256 of the file bytes that were read (not a re-encoding of the parsed object) and `spec` is those bytes parsed as one JSON object. Optional `id` and `version` beside `document` are included in that object only when the configuration names them. `id` must then equal the document's `id`, and `version` must equal the document's `content_version`. A mismatch is exit `1` and no run folder is written. The same `{spec, sha256}` value is passed to every simulator, including `mock`: the verifier does not special-case a simulator, and `mock` echoes whatever world object it was given. The verifier does not look a world up, download one, or substitute another document. `trial.worlds_root` stays an optional path handed to evaluators; it is not a catalog, and a file sitting there is not opened unless `document` names it. A world someone else supplies is read and passed through the same way. The simulator refuses a document it cannot build. `id` here is the world's own name, such as `hallway-open`.

### Closed loop

With `--robot` and `--sim`, the config's optional `trial.duration_s` (a number greater than 0 and at most 600) and `trial.command` (a JSON object, default `{}`) close the control loop between the robot and the simulator. The simulator closes the loop, not the verifier: the verifier hands the loaded robot to the simulator's `run_with_robot`. The loop is used only when `trial.duration_s` is set, the simulator is a `ControlledSimulator` (livingproof-sim: it has `run_with_robot`) and the robot is a `ControllableRobot` (livingproof-robot: it has `model()` and `control()`). In every other case, such as a simulator without `run_with_robot`, a robot without `control`, no `trial.duration_s`, or only one of `--robot` and `--sim`, the trial runs exactly as described above, and `trial.command` is ignored.

In the closed loop the order is: `robot.model()` is called once and `model.to_config()` is added to the setup config as `robot_model` (the `trial`, `world` and `robot` keys stay); `setup(config)`; the robot is driven as above (`capabilities()`, `observe()`); `run_with_robot({"name": <trial>, "steps": n, "command": <trial.command>}, robot)` with `n = round(duration_s / control_dt_s)`, where `control_dt_s` comes from the robot's model; and `stop()`, always. The simulator calls `robot.control(sensors, command)` once per control period, so it is called `n` times, and `trial.command` reaches every call unchanged. The robot's `apply()` is not called.

Recording: the simulator's observations go to `sim-observations.mcap` as above (the start plus one per control period, so `n + 1`). The robot's `observations.mcap` keeps its `observe()` message first, then one `/robot/observation` message per `control` call: `{"time_s": (tick - 1) * control_dt_s, "values": {"tick": <1-based tick>, "actuator_targets": <what control returned>}}`. A `control` that raises, including `SystemExit`, or that exceeds `--robot-timeout`, fails the run (exit `1`) with a message naming the robot and the tick, whatever the simulator does with the error. This holds even when the simulator catches the error and carries on: the verifier's own record of the failure fails the run. With no evaluator stop, a simulator that returns without ever calling `control`, or that calls it a different number of times than the `n` ticks the verifier planned, fails the run (exit `1`), because the loop was not closed. Every such execution error once the loop has run, including a `run_with_robot` that does not return a list of `SimulationObservation` and a `stop()` that fails after the loop, still writes the run folder: verdict INCONCLUSIVE (never FAIL), the recorded manifest's `trial.outcome` `ERROR`, `stop.json` (role `stop-record`) holding livingproof-sim's `execution-error` record with the error, and no evaluator run. The exit `1` message ends by naming that `run.json`. Before each `control` call an internal check may request a stop. The first stop is final: the robot is not called again, and a later `control` call is counted and answered with that same stop. When the simulator lets the stop out of `run_with_robot` after exactly that many calls, the trial is a mission failure: exit `0`, verdict FAIL, and `stop.json` (the stop record) is listed in `run.json` with role `stop-record`. The declared evaluators are not run. A stop the simulator swallows, or follows with further `control` calls, is an execution error (exit `1`, trial recorded as `ERROR` as above). Each recorded tick is the number of its own `control` call. `robot_model` is not recorded in `run.json`: livingproof-results' run schema has no field for it yet, and this repository adds none. An invalid `trial.duration_s` or `trial.command`, or a duration that gives no control tick (or more than 1,000,000), is exit `1` before any simulator is set up; the first two are checked before the robot or simulator is resolved.

Exit codes: `0` the run completed and its run folder `runs/<id>/` (with `run.json`) was written (whatever the verdict, including FAIL); `1` the run could not execute and no run folder was written, so `--output` is left untouched, except for a simulator trial that started (`run` or `run_with_robot` was called) and then failed, whose trial is recorded as `ERROR` (see `--sim` above) (an unknown robot name, or a robot whose `capabilities()` or `observe()` fails or returns the wrong type, is exit `1` too, as are an unknown simulator name, whose message lists the installed simulators, an invalid `trial.world` (including a missing world document, or an `id` or `version` that does not match that document), an invalid `--robot-timeout`, a robot call that raises `SystemExit` or exceeds `--robot-timeout`, and a simulator whose `setup`, `run` or `stop` raises or whose `run` does not return a list of `SimulationObservation`); `2` usage error. An evaluator that leaves a symlink in `{result}` or `{result_dir}`, or replaces either folder with one, is refused with exit `1`; links are never followed.

Every option can also come from an environment variable: `LIVINGPROOF_VERIFIER_CONFIG`, `_OUTPUT`, `_EVALUATOR` (space-separated paths), `_SCENARIO`, `_ROBOT`, `_ROBOT_TIMEOUT` (`LIVINGPROOF_VERIFIER_ROBOT_TIMEOUT`), `_SIM` (`LIVINGPROOF_VERIFIER_SIM`) and `_RESULT_FILE`. A flag beats its environment variable.

`--result-file PATH` writes `run_json=<path>`, `run_id=<id>` and `verdict=<PASS|FAIL|INCONCLUSIVE>` lines after a completed run, so CI can read them without parsing stdout. In GitHub Actions, for example, `cat "$LIVINGPROOF_VERIFIER_RESULT_FILE" >> "$GITHUB_OUTPUT"`. If the run can't execute, the file isn't written.

### Scenario

`--scenario walk-hallway@0.1.0` (environment variable `LIVINGPROOF_VERIFIER_SCENARIO`, or `trial.scenario` in the config; a flag beats its environment variable, which beats the config, and an empty value is unset) makes the verifier resolve that scenario's limits, command and time limit in package code, before any robot or simulator is resolved. Nothing is resolved in a workflow or Action.

The spec is the scenario parameter file (`scenarios/<id>/parameters.json`) shipped by the `livingproof-scenario-parameters` package, which robot-capability-specs releases. Its inputs come from three files the config names, each relative to the config file or absolute: `trial.world.document` (the world document, as for `--sim`), `trial.robot_profile` (the robot profile, for its `class` and `dimensions.width`) and `trial.configuration_profile` (the selected configuration profile, for `locomotion.fall_base_height`). The resolver is the package's own, so the verifier holds no formula. The verifier does not look up, download or substitute a spec, world or profile. These are exit `1`, and no run folder is written: a scenario that is unknown or not installed at that revision; a world document that is not the scenario's world (its `id` and `content_version`); a missing, unreadable or non-object file; a missing `trial.world.document`, `trial.robot_profile` or `trial.configuration_profile` that the spec reads an input from; an input the spec cannot resolve (a missing value, a wrong unit, a robot class with no wall clearance); and a time limit over the 600 s duration cap.

The resolved scenario is recorded in the evidence manifest the evaluators receive, with or without `--sim` (a run with a scenario and no simulator records a copy of the configured manifest with these fields, and nothing else changed). Three fields are set, with the shapes of robot-capability-specs' run manifest: `scenario` is the reference, `parameters` maps every name the spec resolves to its number, string or boolean, and `world` gains the world document's `id`, `version` (its `content_version`) and `sha256` (of the file bytes). For `walk-hallway@0.1.0` on `hallway-open` and the Unitree G1 `parameters` is `command_speed` 0.5, `wall_clearance` 0.05, `route_length` 5.5, `clear_width` 1.5, `robot_width` 0.52, `robot_class` `humanoid`, `fall_base_height` 0.5, the limits `time_limit` 27.0 (2 × 5.5 m ÷ 0.5 m/s + 5 s), `lateral_limit` 0.49, `exit_segment` 0.75 and `fall_height` 0.5, and the precondition `fits_width` `true`. A robot that does not fit has `fits_width` `false`: the verifier records it and still runs the trial; reporting it is for the evaluator. Limits are the spec's rounded values.

Unless the config sets them, `trial.duration_s` is the scenario's `time_limit` and `trial.command` is its command. A constant command of forward speed, sideways speed and turn rate is `{"velocity_command": [forward, sideways, turn rate]}`, so walk-hallway gives `{"velocity_command": [0.5, 0, 0]}` and 27 s. A `trial.duration_s` or `trial.command` in the config wins, and the recorded limits are still the scenario's. The closed loop (above) needs a controllable robot and a controlled simulator as before; the limits are resolved and recorded either way. The scenario evaluator still needs the world's places to grade a trial. `world.sha256` is the digest of the file to check them against.

## Run the mock system test

CI runs the end-to-end mock system test through livingproof's shared `system-test.yml` workflow (the `system-test-mock` job). It installs this pull request's candidate wheel into the pinned Living Proof runtime image and runs the verifier through verify-action with the built-in `mock` robot **and the `mock` simulator** (`--robot mock --sim mock`). It does this for three cases, `pass`, `fail` and `advisory`, and checks each verdict, the verifier version, the MCAP observations and the simulator's provenance.

The `system-test-sim-evidence` job then downloads every case's results and runs `tools/check_system_sim.py` on them. Each case (`pass`, `fail`, `advisory`) must be in its own results artifact, holding exactly one `run.json` that records that case's verdict (PASS, FAIL or INCONCLUSIVE). The job fails, naming what is missing, unless each `run.json` also has `provenance.simulator.name == "mock"` with a version and entry point, and lists `trials/<trial>/observation/sim-observations.mcap` with a matching sha256. That MCAP must hold `/sim/observation` messages, and the first must echo the fixture world (`hallway-open`). The job summary shows the simulator's name, version and entry point, the sim artifact's path and sha256, and the message count. Both jobs are required: the `Repository verification gate` lists them in `needs` and `required-jobs`, so a failing mock run or a missing simulator blocks the merge. The `verify` job also runs `tools/check_workflow_pin.py --resolve-tags`, which fails unless the pinned `system-test.yml` SHA (livingproof v4.8.3) is the commit its `# vX.Y.Z` comment's tag points at, both in the recorded `RELEASED_PINS` map and on GitHub.

Each case's results are uploaded as `verifier-candidate-results-<case>-<run-id>-<attempt>` (retained for 14 days):

- `index.json`: Derived index of all runs in the results folder.
- `runs/<id>/run.json`: Versioned run record (`livingproof-run-result/2.0.0`) with verdict, timestamps, provenance (including `provenance.simulator`) and artifact metadata. Each evaluator's verdict, and from them the run verdict, is the result's own verdict when it carries one. A scenario result that carries none (`livingproof-evaluator-result/1.x`, where the grade is `scenario.steps[].verdict`) folds its steps: any FAIL is FAIL, otherwise any INCONCLUSIVE, NOT_EVALUATED or unknown step is INCONCLUSIVE, otherwise PASS.
- `runs/<id>/trials/<trial>/observation/observations.mcap`: MCAP recording of the `mock` robot's `observe()` output.
- `runs/<id>/trials/<trial>/observation/sim-observations.mcap`: MCAP recording of the `mock` simulator's observations, one `/sim/observation` message each. It shows that the simulator ran the trial.
- `runs/<id>/trials/<trial>/evidence-manifest/manifest.json`: The trial's evidence manifest. Without a simulator this is the configured file. With a simulator it is that file used as the plan input, with top-level `trial.name`, `trial.path` (`trials/<name>/trial.json`) and `trial.sha256` for the trial this run drove. `trials/<name>/trial.json` beside it is that trial's simulator observations. `trial.outcome` is present for every simulator trial: `PASS`, `FAIL` or `ERROR`. It records how the trial executed; `run.json` `verdict` is the grade.
- `runs/<id>/evaluators/<evaluator>/<trial>.json`: The evaluator's result.

To check downloaded results yourself:

```bash
gh run download <run-id> -R Living-Proof-Labs/livingproof-verifier -p 'verifier-candidate-results-*' -D system-test-results
uv run python tools/check_system_sim.py --simulator mock --world-id hallway-open \
  --artifact-prefix verifier-candidate-results \
  --case pass=PASS --case fail=FAIL --case advisory=INCONCLUSIVE system-test-results
```

## Scope

Run a configured robot trial, call its declared evaluators, and write each run as a results run folder (`run.json` plus its files). No rendering, history, or CI integration.

## Technology

Python, versioned JSON.

## Role in Living Proof

Verifier runs a trial and writes one run folder per run, `runs/<id>/`, through the `livingproof-results` writer under the folder it is told (`--output`). It will know nothing about stores, folders or where its output ends up. A recorded FAIL will be a result. A run that couldn't execute will be a different outcome and will stay distinct from a FAIL.

```mermaid
flowchart LR
    V["Verifier<br/>runs a trial"] -->|writes| J["Run folder<br/>run.json and files"]
    J -->|files| R["Results tool"]
    R -->|"runs/id/"| F[("Results folder")]
    F <-->|"push and pull"| A["Store adapters<br/>such as GitHub artifacts"]
    F -->|copied by| S["Assemble<br/>one static directory"]
    W["Viewer and<br/>evaluator views"] -->|copied by| S
    S -->|"served locally or<br/>published to Pages"| B["Browser"]
    classDef here fill:#ffe08a,stroke:#b8860b,stroke-width:3px,color:#000
    class V,J here
```

*Highlighted: this repository's part.*

## Contracts

- **Run result** (to produce): one JSON file per run that will validate against a versioned JSON Schema. It will hold:
  - `id`, a UUIDv7 that orders runs by time;
  - what ran and its verdict;
  - provenance: the commit, the config ref or hash, the verifier and evaluator versions, start and end times, and an optional CI run URL.

  It will never say where the file is stored.
- **Evaluator results** (to consume): each evaluator owns its schema in its own versioned package, such as livingproof-evaluator-run and livingproof-evaluator-scenario. That part exists today; how evaluator results will sit inside a run result is still open.

Where the run-result schema package lives is still an open question. It could be here, as the producer, matching how the evaluators own their schemas, or in Results.

## Relationships

[Living Proof](https://github.com/Living-Proof-Labs/livingproof) runs Verifier and hands its output to [Results](https://github.com/Living-Proof-Labs/livingproof-results).

In the planned design:

- [Results](https://github.com/Living-Proof-Labs/livingproof-results) will take over the run file once Verifier has written it.
- [Verify Action](https://github.com/Living-Proof-Labs/verify-action) will run Verifier in CI through the coordinator. It will only read, and it will never post to pull requests.
- [Living Proof](https://github.com/Living-Proof-Labs/livingproof) will be the coordinator. It will discover this package's command through the `livingproof.commands` Python entry point ([plugin docs](https://github.com/Living-Proof-Labs/livingproof/blob/main/docs/plugins.md)), once this repo's #1 adds it. It will run the steps in order and refuse contract versions that don't match. This package will never import the umbrella CLI, and CI workflows will call the same commands.

## Design decisions

These were agreed in discussion on 2026-12-07. They are the intended design. None of it is built yet.

- **The results folder is the interface.** It will also be the default store, using only the filesystem: one `runs/<id>/` folder per run, holding its `run.json` and files, plus an `index.json` derived from the runs. Results code will build and rebuild `index.json` from `runs/`, and both pull and assemble will call it. Because the index can be rebuilt at any time, it will never be the source of truth.
- **Each run will have a UUIDv7 id.** UUIDv7 ids are ordered by time, so runs will sort without a lookup. A run file will say what ran and its provenance, but never where it is stored. The results tool will turn the id into a location.
- **Adapters will push and pull.** Every non-filesystem store will be an adapter with two jobs: push a folder's new runs up, and pull runs back down into the same folder layout. Both will be keyed by id, so repeating either will be safe.
- **The viewer will be static.** The viewer and the evaluator views will be static files in the Living Proof image, delivered as release tarballs rather than npm packages. An assemble step, run through the `livingproof` CLI, will copy them and the results folder into one directory, and will call Results code to write `index.json`. The CLI will serve that directory over HTTP for local viewing, because a browser can't fetch JSON over `file://`. The report Action will publish the same directory to Pages. There will be no server-side code.
- **Verify and report will be separate.** Verify will be read-only, and report will deploy Pages. Workflows will never request `pull-requests: write`, and results will never go into PR comments.
- **CI wrappers will stay thin.** CI integrations will only call tested package code, because they will be rewritten for GitLab, CircleCI and others. Contracts will ship as versioned packages with JSON Schemas. The `livingproof` coordinator will refuse mismatched contract versions. (It has no version check today.)

The standing org rule also applies: `>=` floors state true minimums, and only `uv.lock` moves.
