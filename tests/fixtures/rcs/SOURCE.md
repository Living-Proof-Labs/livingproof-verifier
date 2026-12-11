# Vendored robot-capability-specs schemas (test fixtures only)

`run-manifest.schema.json` and `robot-profile.schema.json` are byte copies of
`specs/robots/` in [robot-capability-specs PR 180](https://github.com/Living-Proof-Labs/robot-capability-specs/pull/180)
at `032c2896c957159cc6a28e36b2b92c0bcbe06c3e` (rcs#179: the run manifest's one `trial`).
`run-manifest.schema.json` takes its `sha256` definition from `robot-profile.schema.json`.

`tests/test_rcs_trial_schema.py` validates the `trial` object the verifier records
against `run-manifest.schema.json#/properties/trial`. The verifier does not depend on
robot-capability-specs at runtime. Refresh these copies from the release that ships PR 180.
