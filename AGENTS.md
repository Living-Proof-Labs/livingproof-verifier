# Agent instructions

<!-- renovate: guidelines -->
[collaboration-guidelines v9.21.3](https://github.com/Living-Proof-Labs/collaboration-guidelines/blob/v9.21.3/AGENTS.md)
applies, with its procedures, to every change in this repository.
Resolved adoption commit: `d8192d8af6d671de422b9ea2ae0105ab43bf877f`.

Local additions:
- This repository provides the `livingproof-verifier` distribution and its
  `verify` entry point under `livingproof.capability.commands`.
- Do not depend on the `livingproof` umbrella CLI.
- Keep evaluator boundaries: never name, pin, or special-case a specific
  evaluator.
- Keep a recorded `FAIL` verdict distinct from a failed execution.
- No network, report rendering, or storage-provider code.
- Original repository content is Apache-2.0.
- Use `task setup` and `task verify`.
- Substantive changes stay in a draft pull request until independent review.
- Do not enable new registry/security permissions or alter organization settings.
