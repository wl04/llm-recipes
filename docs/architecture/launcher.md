# Launcher architecture

The launcher manages local language models on one Linux workstation. A **profile** records what to run, an **instance** records what started, and a **Job** records authorized work. None of these objects substitutes for either of the others. Editing a profile cannot change a running service.

- [Runtime contracts](runtimes.md): selection, preparation, adapter capabilities and execution.
- [Terminal interaction](terminal.md): navigation, reviews, recovery and acceptance by size.
- [Dependencies and release evidence](../research/dependencies.md): selection policy, provenance, pins and limits.
- [Command reference](../commands.md) and [operator guide](../operator-guide.md): supported operations and workstation checks.

## Service boundaries

The Python 3.14 distribution installs `llm_recipes` and the `llm-recipes` entry point. Resolve packaged resources without Git, a checkout or a particular working directory. Under `src/llm_recipes/`:

| Boundary | Responsibility |
| --- | --- |
| `domain/` | Pure policies for compatibility, settings, capacity, recommendations and preparation. No UI, database or process access. |
| `application/` | Commands, queries, immutable results and explicit interfaces to external systems. Own orchestration, including Jobs and recovery. |
| `infrastructure/` | Implement the interfaces with SQLite, filesystems, transfers, processes, Docker, hardware and managed clients. |
| `adapters/`, `benchmarks/` | Describe capabilities and translate typed requests and evidence for a specific runtime or benchmark provider. Do not schedule work. |
| `bootstrap.py` | Select concrete providers and assemble services. No plugin discovery or ambient provider selection. |
| `cli/`, `tui/` | Parse input and present the same decisions, blockers and remedies. Do not build execution commands or infer permission from a visible control. |

Use frozen values with immutable members and explicit schema versions across boundaries. Validate external inputs before constructing them. Bound JSON size and depth; reject duplicate keys, nonfinite numbers, wrong types and extra keys in closed records, including nested ones. A boolean is not a schema number. Treat third-party reports as evidence, not launcher commands. Redact secrets **before** persistence or display, including errors and log fragments.

## From observation to execution

1. **Observe** a specific scope. Return stable keys, revision, time, freshness, access and blockers. Doctor compares expected and observed state. Distinguish absent, inaccessible, changed and uncertain. An inspection must not initialize, authenticate, repair, download, create work or silently switch targets.
2. **Review** an immutable request against a snapshot. Resolve exact targets, settings, reuse, required steps, costs, warnings, access and blockers. Include the effects of temporary services and cleanup. A preview is not an approval. Blocked and no-work reviews cannot be submitted.
3. **Admit** a reviewed digest with a stable client submission ID. Check prior admission first. Revalidate the plan, revisions, identities and reservations. Commit the approval, complete ordered steps, references, claims and receipt together or not at all. A material difference requires a new decision.
4. **Execute** in a bounded worker, not a permanent daemon or a UI task. Claim the expected Job revision with an owner nonce. Recheck the approved scope immediately before each effect. Record intent durably, perform external work **outside** the transaction, then verify and commit its receipt. A crash between any of these steps is not permission to repeat an effect.

Use one local SQLite database, parameterized SQL, foreign keys on each connection, a rollback journal, bounded busy waits and a separate connection per owner. Keep read snapshots short and use `BEGIN IMMEDIATE` for writes. Acquire competing claims in stable order, including shared digests, installations, ports and exclusive GPU tests. Neither a PID nor a timeout proves that an external writer has stopped.

### Job decisions

| Evidence | Safe response |
| --- | --- |
| Approval committed but no worker claimed it | Check R4. Resume the same Job, not a new submission. |
| Running or blocked | Expose actual step progress or the unmet prerequisite. Reauthentication is explicit and cannot expand scope. |
| Cancellation requested | Signal only the owned operation or verified live process group. Confirm termination of children and temporary services before reporting cancellation or freeing claims. |
| Effect or ownership uncertain | Keep claims. Reconcile against independent evidence. Do not retry, delete or dispatch the rest of the plan during reconciliation. |
| Partial failure | Distinguish completed, failed, skipped and unstarted targets. Review a new attempt for confirmed failures only; reuse verified outputs and preserve parent evidence. |
| Lost acknowledgment | Look up the original submission ID. Unknown is not absent. Only proven absence permits explicit resubmission of the same revalidated request. |

See [submission recovery](../commands.md#recover-an-interrupted-submission) for the CLI. Test concurrent clients with real processes and temporary on-disk stores, not just in-memory SQLite.

## Recovery contracts

### R1: One resource authority

Support one managing account and one store per workstation. The authority lives in `.llm-recipes-authority` under the account home from the system user database, outside configurable roots and launcher versions. Under a stable lock, bind the store UUID, canonical database path, physical file and root identities. Check the binding for clients, workers and cleanup. Refuse a copied database even with the same UUID, a competing store, changed roots and cross-store deletion. A Docker context alias must not create a second claim on the same daemon object. These locks do not coordinate unrelated host processes or independent accounts.

Configuration, state, managed data and cache have separate unversioned XDG defaults. Data precedence is global `--data` → `LLM_RECIPES_DATA` → `settings.toml` → platform default. `paths` and the filesystem/free-space preview do not write or reserve space. A preview binds the existing ancestor; recheck its identity before creating storage. Only demonstrably empty storage is eligible for first use. `init --data PATH` saves the choice; `--data PATH init` does not. An uncertain settings publication requires recovery at the registered path. Never infer permission to reinitialize, relocate or adopt data from a missing or conflicting registration.

### R2: Endpoint lifetime

Before changing a managed client, reserve the normalized loopback port for the reviewed service, including model, image and effective settings. Persist intent before editing. Preserve the reservation through Stop, restart, profile removal, history clearing and uncertain writes. A static URL or matching served model ID is not proof of identity.

Verification and benchmarking must lease the exact live instance and endpoint before sending requests. Recheck identity on connection and invalidate results on observed replacement. Block Stop, replacement, release and rebind until the consumer finishes or cancellation is confirmed. Reconcile abandoned leases before reuse.

Reconcile interrupted client edits under the client lock. Detach every managed reference before release; rebind requires a reviewed replacement and client update. Release the old reservation last. Test interrupted rebind, concurrent Stop during a borrowed-instance benchmark and a different service on the same port with the same API model ID.

### R3: Upgrade compatibility

Keep launcher versions, runtime bundles, catalog data and optional tools independently versioned. The [managed upgrade](../operator-guide.md#upgrade-rollback-and-uninstall) uses a stable lock shared with admission. Refuse conflicting commands and incompatible activity. Verify an authenticated kit, validate the registered store read-only, stage a private nonrelocatable environment and smoke-test the installed command. Verify a backup and test both clients against it before activation.

Both versions must be able to read **and write** throughout the rollback window. Switch the stable entry point atomically without changing the live schema. Test interruption before and after activation. Startup must preserve profiles, receipts and claims without replaying Jobs. Rollback switches executables; never restore a backup over newer writes. Uninstall removes only the verified managed command.

The schema 3 store uses a separate compatibility boundary from schemas 1 and 2. The launcher does not migrate those stores. It refuses activation before changing the database or the stable entry point. A fresh store does not create a rollback relationship with another store.

Store diagnostics use the same read-only authority and schema checks as admission. Report a trusted version only when the launcher application and its schema can be read safely. Report an incomplete registration or an unreadable rollback journal without attempting recovery.

### R4: Unclaimed work

Resume only approved queued work with valid reservations, no owner, no cancellation, no execution intent and no effects. Revalidate the same immutable plan. Race a delayed original worker against CLI and TUI recovery after admission but before claim. One conditional revision claim wins; losers observe that Job. Require one execution of each approved effect. Changed inputs require review, uncertain ownership requires reconciliation.

### R5: Admission receipts

Keep a store-lifetime receipt keyed by store and submission ID, independent of removable Job details. Record the digest, original Job ID, admission time and disposition. Clearing details and marking `history_cleared` are one transaction. Test lost acknowledgment → completion → purge → lookup and resubmit. The same digest confirms prior admission without spawning, even if inputs changed. A different digest conflicts. An unreadable store yields unknown, never absence.

The terminal records a private, bounded submission handle before dispatch. A handle records correlation, not approval or Job progress. Hold its sender lock until admission returns. Prove absence only under that lock on the same readable store. A check never dispatches or discards a handle. Retain unknown handles; dismiss resolved handles only after verification. Do not store a draft, paths or review inputs in a handle.

### R6: Independent runtime bundles

Require a separately trusted digest of the exact manifest bytes. Check the interface, platform and complete inventory of build context, locks, templates and helpers: relative paths, file types, modes, sizes and digests. Reject unsafe links, collisions, missing and undeclared inputs. Publish the immutable digest directory without replacement only after complete verification. Resolve helpers relative to that directory. Test the installed launcher with the checkout and staging directory unavailable. [Runtime identities](runtimes.md#runtime-identities) distinguish this proof from an installed image.

## Retention and removal

Clearing history, forgetting a reference, removing managed bytes or an installation, deleting a profile and uninstalling the launcher are distinct operations. None cascades into model deletion. Keep up to 512 terminal Job details plus parents needed by active retries. Preserve admission, ownership and recovery evidence independently. Reports have separate limits; offer export before deletion.

Review at most 32 exact items in one category. Recheck references, active and uncertain Jobs, leases, stopped and running containers, ownership, physical identity and reclaimable space under the cleanup reservation. Deny removal on unknown Docker state or missing proof. Equal bytes, a recovered tree or a registered library entry do not establish ownership.

For physical deletion, require sealed managed children, Linux birth time and mount identity, and no-replace quarantine. Cooperating writers are essential: checking an inode and unlinking it are not one atomic operation. Remove only eligible untagged images by immutable ID without force or parent pruning. After interruption account for individual effects; do not repeat an uncertain deletion or initiate an undispatched one. See [cleanup and retention](../commands.md#cleanup-and-retention).

## Release acceptance

- Run `bash scripts/check.sh` serially in a clean environment. Verify package contents, locked dependencies, offline installed startup outside the checkout, all three adapters, deterministic planning and refusal, contention, recovery, generated documents and installed workflows. Test refusal before incompatible activation and rollback between compatible launchers with real SQLite. Synthetic clients do not establish compatibility between actual released versions.
- For release acceptance also exercise the [terminal matrix](terminal.md#acceptance-matrix) against the installed package. Verify imports come from the wheel. Report repeated cases separately. Inspect rendered output and obtain independent review of packaging, persistence, execution uncertainty, authentication, cleanup, accessibility and failure reporting. Repeat affected checks and the integrated gate after corrections. Record exact revision, commands, results and unresolved limits in the issue or PR.
- Keep [opt-in workstation checks](../operator-guide.md#opt-in-workstation-checks) separate. Record actual GPU, engine, artifacts and results per engine. CPU fixtures cannot establish real downloads, credential handling, Docker builds, GPU fit or inference, client writes, benchmark performance, terminal contrast, workstation upgrades or physical cleanup. Each live operation and any publication requires explicit authorization.
