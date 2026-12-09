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
- `--scenario` is accepted but has no effect yet.
- `--sim` runs a trial through an installed simulator; only the built-in `mock`
  exists so far, and worlds are passed through, not resolved.

## First useful action

Run one configured trial and write its run folder under `results/`:

```sh
livingproof verifier run --config verifier.json --output results/
```

Every command and option is on the [Commands](../commands.md) page. What the
verifier writes is on [Contracts](../contracts.md).

- [Documentation home](https://docs.livingprooflabs.com/)
- [Repository overview](../README.md)
- [Contribute](contribute.md)
- [Help](../help.md)
