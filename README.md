# livingproof-verifier

## Scope

Run a configured robot trial, call its declared evaluators, and write versioned JSON results with evidence references. No rendering, history, or CI integration.

## Technology

Python, versioned JSON.

## Role in Living Proof

Verifier runs a trial and writes one run JSON per run, wherever it is told. It knows nothing about stores, folders or where its output ends up. A recorded FAIL is a result. A run that couldn't execute is a different outcome and stays distinct from a FAIL.

```mermaid
flowchart LR
    V["Verifier<br/>runs a trial"] -->|writes| J["Run JSON<br/>one file per run"]
    J -->|files| R["Results tool"]
    R -->|"runs/id.json"| F[("Results folder")]
    F <-->|"push and pull"| A["Store adapters<br/>such as GitHub artifacts"]
    F -->|copied by| S["Assemble<br/>one static directory"]
    W["Viewer and<br/>evaluator views"] -->|copied by| S
    S -->|"served locally or<br/>published to Pages"| B["Browser"]
    classDef here fill:#ffe08a,stroke:#b8860b,stroke-width:3px,color:#000
    class V,J here
```

*Highlighted: this repository's part.*

## Contracts

- **Run result** (produced): one JSON file per run that validates against a versioned JSON Schema. It holds:
  - `id`, a UUIDv7 that orders runs by time;
  - what ran and its verdict;
  - provenance: the commit, the config ref or hash, the verifier and evaluator versions, start and end times, and an optional CI run URL.

  It never says where the file is stored.
- **Evaluator results** (consumed): each evaluator owns its schema in its own versioned package, such as livingproof-evaluator-run and livingproof-evaluator-scenario.

Where the run-result schema package lives is still an open question. It could be here, as the producer, matching how the evaluators own their schemas, or in Results.

## Connections

- [Results](https://github.com/Living-Proof-Labs/livingproof-results) takes over the run file once Verifier has written it.
- [Verify Action](https://github.com/Living-Proof-Labs/verify-action) runs Verifier in CI through the coordinator. It only reads, and it never posts to pull requests.
- [Living Proof](https://github.com/Living-Proof-Labs/livingproof) is the coordinator. It discovers this package's command through the `livingproof.capability.commands` Python entry point ([plugin docs](https://github.com/Living-Proof-Labs/livingproof/blob/main/docs/plugins.md)). It runs the steps in order, and it refuses contract versions that don't match. This package never imports the umbrella CLI. CI workflows call the same commands.

## Design decisions

These were agreed in discussion on 2026-12-07. They are the intended design. Not all of it is built yet.

- **The results folder is the interface.** It is also the default store, and it uses only the filesystem: `runs/<id>.json`, plus an `index.json` derived from the runs. The index can be rebuilt at any time, so it is never the source of truth.
- **Each run has a UUIDv7 id.** UUIDv7 ids are ordered by time, so runs sort without a lookup. A run file says what ran and its provenance, but never where it is stored. The results tool turns the id into a location.
- **Adapters push and pull.** Every non-filesystem store is an adapter with two jobs: push a folder's new runs up, and pull runs back down into the same folder layout. Both are keyed by id, so repeating either is safe.
- **The viewer is static.** The viewer and the evaluator views are static files in the Living Proof image. An assembly step puts them and the results folder into one directory. The CLI serves that directory over HTTP for local viewing, because a browser can't fetch JSON over `file://`. The report Action publishes the same directory to Pages. There is no server-side code.
- **Verify and report are separate.** Verify is read-only, and report deploys Pages. Workflows never request `pull-requests: write`, and results never go into PR comments.
- **CI wrappers stay thin.** CI integrations only call tested package code, because they will be rewritten for GitLab, CircleCI and others. Contracts ship as versioned packages with JSON Schemas. The `livingproof` coordinator refuses mismatched contract versions. `>=` floors state true minimums, and only `uv.lock` moves.
