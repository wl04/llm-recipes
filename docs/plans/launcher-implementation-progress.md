# Launcher execution checkpoint

Integration: `redesign/launcher`. Last verified on origin: `7668d3a765167cdadf2f3e4465bdeb56e019bd9e` (Wave 2.1); Wave 1 `381bd3d`; planning checkpoint `6380259`. Initial checkout matched the seven approved paths on `a08fdb7`.

## Wave 0 — integrated

Lead verified 480 archived blobs against the planning commit. Ignored files and old environments remain in place. Active CI, package, contracts, CLI parity and isolated sdist → wheel checks passed: 72 tests (0.83 s), 1.54 s gate. Review 1 blocked on seven issues. Reproduced and corrected typed seams, input immutability and types, TOML depth/FIFO handling, import aliases and optimized checks. Independent review 2 confirmed closure. [Dependency evidence](launcher-dependency-evidence.md). Editor cascade findings under `legacy/` are outside the active gate.

## Wave 1 — integrated

Lead B1a: `d899cda`–`19cd56c`. Integrated B1b `34ce81d` as `89011c8` and U1 `ff58d6a` as `5a26c79` from `~/Dev/worktrees/llm-launcher-{b1b,u1}`. `5932da3` composes diagnostics and observations; `3f4d196` connects the shell and checks [navigation](../ui/navigation.md), [actions](../ui/actions.md) and installed headless execution outside the checkout.

Review 1 (`93c94e19`) blocked B1a. `8789b60` and `c7dbedd` cover missing or contradictory reservation, step and receipt evidence, persistent cancellation, endpoint aliases and interrupted operations, worker contention, changed roots, bounded backup and progress counters. Follow-up review `2a0bd522` covers the frozen B1a/B1b/U1 lanes. First integrated gate: 246 passed (30.75 s), 32.34 s total, strict mypy on 57 files. Pilot checks exercise all five supported geometries and undersize recovery. Inspected fixture renders at 80×24, 120×30 and 160×45; selection and actions stayed visible and the optional revision column collapsed at 80. Physical terminal contrast and rendered Mermaid review remain unverified.

Review 2 (`2a0bd522`) confirmed six fixes and blocked on four remaining cases. `7043968` verifies completed live effects before releasing claims, rechecks competing receipts on failed revalidation, stores recoverable endpoint identity and restricts Docker arguments to public command shapes. All eleven new negative scenarios failed before the fix. `424b111` adds resource and reference persistence. `f729445` proves the detached process primitive with a real child, isolated storage and fake effect after the invoking parent exits. Integrated CPU gate: 261 tests in 31.28 s, 32.94 s total, 62 files checked with strict mypy. Primary editor checks passed on changed code. Some auxiliary ast-grep runs did not confirm clean status. Review 3 (`d43fd5c8`) approved Wave 1 and U1 after inspecting the four fixes and integration code.

R1–R5 have database-level proofs. R1 cross-store removal and R3 activation are B6 checks. R2 client behavior and explicit transfer to a serving instance are B3b work. The installed shell is read-only. The worker race uses three process clients; CLI/UI-triggered recovery and effect-specific worker wiring are Wave 2.1 gates. No real adapter workflow has been established.

## Wave 2.1 — integrated

Lead B2a and CLI/worker composition, `launcher-b2b` bundle and update comparison, `launcher-u2a` Jobs and observation/access policy. Both worker checkouts start at `381bd3d` in `~/Dev/worktrees/llm-launcher-{b2b,u2a}`, workflow `d443726d`. The offline inventory, trusted source and fake recovery matrix passed. The resource snapshots below are the input to Wave 2.2.

Integrated B2b `4ab7772`–`b672efc` as `c3befb6`–`69da120` and U2a `32dd2f5`–`f541f67` as `7999f86`–`ce6c669`. Verified both owned trees matched the worker tips. B2a `bfe0ce6`, `f31115e`, `53b716d` and `fe794f4` cover bounded GGUF/safetensors reads, external snapshots, exact HTTPS pins and durable publication. See [dependency trials](launcher-dependency-evidence.md) and [command contracts](../commands.md). No new runtime dependencies. `488fb94` connects Jobs and foreground access. R4: Pilot and CLI race an intentionally delayed original against one durable approval. A separate process test exercises detached resume using an isolated authority. R6: local materialization is independent of Docker; image and update providers use CPU fixtures. Per-profile impacts are B2d work.

Snapshot contract at `b39b2bb`: `Launcher.observe` gives local `Row` summaries without opening every model. Model details include `variants`, `bytes`, `ownership`, `profiles` and variant ID / label pairs. Runtime details include `releases`, `installations`, `profiles` and release ID / label pairs. `Launcher.materials(store).variant(id)` and `.release(id)` revalidate selected `Variant` and `Bundle` inputs. Job details include `steps`, `attempt`, `completed`, `started_at` and `ended_at`. `Operations` supplies review, admission, lookup and recovery to both interfaces.

First gate: 421 passed in 43.66 s; 45.44 s total. Ruff lint/format, typos, ShellCheck, strict mypy (97 files), generated navigation and isolated sdist/wheel smoke passed. Auxiliary editor findings for older Python compatibility do not apply to 3.14. Bundle I/O exceptions propagate to the enclosing directory context manager. Some auxiliary checks remain inconclusive. Independent review `763bc99f` covers `381bd3d..b39b2bb`.

Review 1 blocked three storage failures and four recovery or identity defects. `f278267` binds new transfer partials to a Linux file marker before writing. `09b0040` checks the authorized bundle root and exact staging directory, rejects pivoted snapshot links, persists pre-commit registration evidence, and distinguishes failed validation from an uncertain external outcome. Five partial-provenance cases, six bundle/snapshot cases and four publication/acknowledgment cases failed before correction. Two additional real-store tests cover external references at staging paths. `b34db7d` exercises installed CLI approval, worker execution, shared registration and bundle resolution after removal of the source from its original location. These are isolated fixtures, not a real adapter run.

Second gate at `09b0040`: 438 passed in 44.36 s, 46.29 s total; strict mypy and formatting on 99 files. All 43 selected active Python files passed a primary LSP probe. The 10 latest edited Python files also passed refreshed auxiliary error checks. No changes to the protected archive. Independent follow-up `8e9fcd63` confirmed five closures and blocked on marked partial registration, cancelled or quota-limited publication and post-rename cleanup. Six new cases reproduced those failures. Two additional catalog-failure cases reproduced a lost registration after successful publication.

`4ed9b5f` rejects marked external inputs and binds confirmed non-publication to the approved digest and exact effect intent. A possible rename keeps claims through cleanup and catalog errors. Round 3 (`05f0b689`) confirmed all remaining closures. This requires private local Linux storage and cooperating writers. Loss of evidence before a durable acknowledgment can still require manual inspection; do not release uncertain claims.

Final CPU gate: **446 tests passed in 44.76 s; 46.70 s total**. Locked environment and export, lint, format, strict mypy (99 files), typos, ShellCheck, navigation drift and isolated sdist → wheel execution passed. Targeted primary LSP and refreshed error probes passed. Inspected queued Job renders at 80×24, 100×26, 110×28, 120×30 and 160×45. The identifier wraps at 80 columns; Back, Steps, Resume, Cancel and Help remain visible. This is not a physical-terminal contrast check.

Use the [backend](launcher-backend.md), [TUI](launcher-tui.md) and [libraries](launcher-libraries.md) plans as acceptance criteria. R1–R6 require integrated proofs at their owning gates. No operator reproduction supplied; synthetic scenarios are not proof of the original preparation failure.

## Wave 2.2 — in progress

Start at `7668d3a`. Lead B2d owns the unified preparation plan, change impact, CLI, bootstrap and integration. `launcher-b2c` and `launcher-u2b` in `~/Dev/worktrees/llm-launcher-{b2c,u2b}` own pure settings/compatibility/estimates and shared Textual components respectively (workflow `f8968b59`). Gate: one reviewed multi-step operation, consistent CLI and UI costs, explicit submission, verified outputs and stable Job identity after restart. No real GPU, Docker or client actions.

## Operator only

No real host changes, credential challenge, network model transfers, Docker builds, inference, benchmarks or client writes. At release, validate the workstation sequence in the backend plan per engine and record evidence separately.
