# Launcher execution checkpoint

Integration: `redesign/launcher`. Last verified on origin: `c6aaeee` (Wave 0); planning checkpoint `6380259`. Initial checkout matched the seven approved paths on `a08fdb7`.

## Wave 0 — integrated

Lead verified 480 archived blobs against the planning commit. Ignored files and old environments remain in place. Active CI, package, contracts, CLI parity and isolated sdist → wheel checks passed: 72 tests (0.83 s), 1.54 s gate. Review 1 blocked on seven issues. Reproduced and corrected typed seams, input immutability and types, TOML depth/FIFO handling, import aliases and optimized checks. Independent review 2 confirmed closure. [Dependency evidence](launcher-dependency-evidence.md). Editor cascade findings under `legacy/` are outside the active gate.

## Wave 1 — integrated

Lead B1a: `d899cda`–`19cd56c`. Integrated B1b `34ce81d` as `89011c8` and U1 `ff58d6a` as `5a26c79` from `~/Dev/worktrees/llm-launcher-{b1b,u1}`. `5932da3` composes diagnostics and observations; `3f4d196` connects the shell and checks [navigation](../ui/navigation.md), [actions](../ui/actions.md) and installed headless execution outside the checkout.

Review 1 (`93c94e19`) blocked B1a. `8789b60` and `c7dbedd` cover missing or contradictory reservation, step and receipt evidence, persistent cancellation, endpoint aliases and interrupted operations, worker contention, changed roots, bounded backup and progress counters. Follow-up review `2a0bd522` covers the frozen B1a/B1b/U1 lanes. First integrated gate: 246 passed (30.75 s), 32.34 s total, strict mypy on 57 files. Pilot checks exercise all five supported geometries and undersize recovery. Inspected fixture renders at 80×24, 120×30 and 160×45; selection and actions stayed visible and the optional revision column collapsed at 80. Physical terminal contrast and rendered Mermaid review remain unverified.

Review 2 (`2a0bd522`) confirmed six fixes and blocked on four remaining cases. `7043968` verifies completed live effects before releasing claims, rechecks competing receipts on failed revalidation, stores recoverable endpoint identity and restricts Docker arguments to public command shapes. All eleven new negative scenarios failed before the fix. `424b111` adds resource and reference persistence. `f729445` proves the detached process primitive with a real child, isolated storage and fake effect after the invoking parent exits. Integrated CPU gate: 261 tests in 31.28 s, 32.94 s total, 62 files checked with strict mypy. Primary editor checks passed on changed code. Some auxiliary ast-grep runs did not confirm clean status. Review 3 (`d43fd5c8`) approved Wave 1 and U1 after inspecting the four fixes and integration code.

R1–R5 have database-level proofs. R1 cross-store removal and R3 activation are B6 checks. R2 client behavior and explicit transfer to a serving instance are B3b work. The installed shell is read-only. The worker race uses three process clients; CLI/UI-triggered recovery and effect-specific worker wiring are Wave 2.1 gates. No real adapter workflow has been established.

## Wave 2.1 — next gate

Lead B2a and CLI/worker composition, B2b bundle and update comparison, U2a Jobs and observation/access policy. Freeze the resource snapshots after the offline inventory, trusted source and fake recovery matrix passes.

Use the [backend](launcher-backend.md), [TUI](launcher-tui.md) and [libraries](launcher-libraries.md) plans as acceptance criteria. R1–R6 require integrated proofs at their owning gates. No operator reproduction supplied; synthetic scenarios are not proof of the original preparation failure.

## Operator only

No real host changes, credential challenge, network model transfers, Docker builds, inference, benchmarks or client writes. At release, validate the workstation sequence in the backend plan per engine and record evidence separately.
