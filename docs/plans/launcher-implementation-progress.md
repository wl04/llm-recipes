# Launcher execution checkpoint

Integration: `redesign/launcher`. Last verified on origin: `c6aaeee` (Wave 0); planning checkpoint `6380259`. Initial checkout matched the seven approved paths on `a08fdb7`.

## Wave 0 — integrated

Lead verified 480 archived blobs against the planning commit. Ignored files and old environments remain in place. Active CI, package, contracts, CLI parity and isolated sdist → wheel checks passed: 72 tests (0.83 s), 1.54 s gate. Review 1 blocked on seven issues. Reproduced and corrected typed seams, input immutability and types, TOML depth/FIFO handling, import aliases and optimized checks. Independent review 2 confirmed closure. [Dependency evidence](launcher-dependency-evidence.md). Editor cascade findings under `legacy/` are outside the active gate.

## Wave 1 — in progress

Lead: B1a database, migrations, Jobs, bootstrap, CLI, generators and integration. Worker `launcher-b1b`: execution/diagnostics. Worker `launcher-u1`: Textual shell. Both started at `c6aaeee` in `~/Dev/worktrees/llm-launcher-{b1b,u1}` (run `eac38081`). Next: validate authority, atomic submissions, worker race and endpoint leases, then integrate each lane.

Use the [backend](launcher-backend.md), [TUI](launcher-tui.md) and [libraries](launcher-libraries.md) plans as acceptance criteria. R1–R6 require integrated proofs at their owning gates. No operator reproduction supplied; synthetic scenarios are not proof of the original preparation failure.

## Operator only

No real host changes, credential challenge, network model transfers, Docker builds, inference, benchmarks or client writes. At release, validate the workstation sequence in the backend plan per engine and record evidence separately.
