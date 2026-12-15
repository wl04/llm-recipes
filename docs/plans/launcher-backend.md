# llm-recipes: backend and delivery plan

**First milestone:** from an installed package outside the repository, register a model that has no recipe, prepare a compatible Strata profile, start the service, verify a response and stop the exact instance. A second preparation should explain what it can reuse and do no unnecessary work. Demonstrate the complete path with CPU fixtures before asking the operator to test the workstation.

This is the implementation specification for a new application in the existing repository. The [TUI plan](launcher-tui.md) uses the same contracts and schedule. The [library assessment](launcher-libraries.md) separates approved technology from dependency proposals. This plan does not authorize a repository move, package installation, release, Git operation or change to workstation resources.

## Product boundaries

- Keep the distribution, executable and repository name `llm-recipes`. Use `llm_recipes` as the import package. Target the existing Linux/ROCm workstation and Python 3.14 host first. Treat container interpreter versions as separate contracts.
- Make **Profiles, Models, Runtimes, Instances and Jobs** first-class. A profile is local configuration, not a checked-in recipe. Allow compatible local or remote variants without editing the application, adding a catalog entry or reinstalling it. Do not promise that every engine can run every model.
- Keep working model, runtime, hardware and lifecycle code wherever its contract fits. **Preparation is the known failure area.** Reproduce observed defects before attributing causes. Replace fragmented coordination, not all the code it calls.
- Support Strata, TabbyAPI with ExLlamaV3, and Radiance. Defer ComfyUI, non-LLM workloads and remote fleet management. Replace performance Baselines with optional BetterBench jobs. Functional verification and telemetry remain independent.
- No catalog of historical recipes, baseline imports, mandatory migration, selection stacks, candidate promotion, Git-based trials, service daemon or new compatibility CLI. No old resource is implicitly owned by the new application. New releases must preserve **new** user state.

### Original implementation policy

**Adopt ideas, not implementations.** Use other launchers only to identify user needs, documented interfaces and failure scenarios. Design and write our own Python services, UI, algorithms, tests, fixtures and defaults. Do not copy, translate, vendor or adapt another application's source, UI assets, configuration catalogs, tests or hardware tuning tables. Derive requirements from our contracts and validate them on our hardware. Review the origin of extracted files as well as new contributions.

Reuse suitable code and tests **from this repository** after checking provenance, behavior and fit. Keep attribution and licenses. Using a reviewed library's public API or invoking a separately installed tool such as BetterBench is integration, not a reason to reimplement that tool or import its private code. The [library assessment](launcher-libraries.md) records references and selection criteria.

## One schedule for both plans

Each row starts from the integrated gate above it. **Three implementation slots total, including the lead when writing.** A fourth agent is an optional read-only reviewer of a frozen change, not a fourth implementation stream. Prefer three total and serialize review if memory is tight. Do not start a second team for the TUI. No nested delegation. Parallelism here refers to development, not simultaneous GPU work.

| Wave | Slot A | Slot B | Slot C | Exit gate after sequential integration |
| --- | --- | --- | --- | --- |
| 0 | B0: preserve references, foundation and contracts | — | — | Installed wheel, replacement CI and shared fixtures work in isolation. |
| 1 | B1a: SQLite, claims and Jobs | B1b: device, Docker and process primitives | U1: navigation, shell and layout | Duplicate approval and Docker identity tests pass; shell runs against contract fixtures. |
| 2.1 | B2a: model discovery, acquisition and storage | B2b: runtime sources, update comparison and acquisition | U2a: access, observations and Jobs | Offline inventory, trusted source selection and fake job recovery pass. Freeze resource snapshots for 2.2. |
| 2.2 | B2c: compatibility, capacity and recommendations | B2d: preparation and change impact | U2b: shared settings, review and submission | One approved plan executes with fake adapters. CLI and UI agree on costs, effects and durable job identity after restart. |
| 3 | B3a: Strata integration | B3b: profiles, lifecycle, verification and CLI | U3: Instances and Logs | Installed CLI completes the reference path; real application services drive the first interactive path. |
| 4 | B4a: TabbyAPI | B4b: Radiance | B4c: benchmark provider and monitoring | Adapter suites pass; a fake second benchmark provider exercises the same contract. |
| 5 | U5a: Profiles | U5b: Models | U5c: Runtimes | All workspaces use real services with fake external systems. No new backend dependencies in views. |
| 6 | B6: cleanup, packaging, upgrade and recovery | U6: benchmark UI and cross-workspace tests | — | Clean-install, interruption, retention and UI acceptance matrices pass. |
| 7 | Independent review, fixes and release checks in sequence | — | — | CPU gates green; actual workstation evidence and unverified cases listed separately. |

```mermaid
flowchart TD
    B0 --> B1a & B1b & U1
    B1a & B1b & U1 --> G1[Integrate 1]
    G1 --> B2a & B2b & U2a
    B2a & B2b & U2a --> G21[Integrate 2.1]
    G21 --> B2c & B2d & U2b
    B2c & B2d & U2b --> G2[Integrate 2.2]
    G2 --> B3a & B3b & U3
    B3a & B3b & U3 --> G3[Reference path]
    G3 --> B4a & B4b & B4c
    B4a & B4b & B4c --> G4[Provider contracts]
    G4 --> U5a & U5b & U5c
    U5a & U5b & U5c --> G5[Workspace integration]
    G5 --> B6 & U6
    B6 & U6 --> G7[Review and release checks]
```

**Coordination rules.** The lead owns `pyproject.toml`, locks, migrations numbering, CI, shared contracts, entry points, composition, common fixtures, generated outputs and integration docs. A lane owns its named subtree and matching tests. If a contract is missing, pause dependent work, integrate the smallest contract and a failing scenario first, then distribute the same revision to all lanes. No speculative edits to another lane. Only use isolated writable checkouts with authorization; otherwise serialize writers and parallelize read-only analysis. Integrate one lane at a time. Run one heavyweight check at a time. Do not stage, commit, push, prune or create worktrees without permission.

At each gate require a focused independent review of nontrivial behavior, a reproduction or contract test for each fix, clean diagnostics, `bash scripts/check.sh` and a short evidence record: implemented scope, tested cases, unresolved risks and next safe starting point. Stop at a failed gate. Review and fix in bounded rounds; do not treat a simulated external service as workstation evidence.

### Feature acceptance index

Use these IDs in the delivery evidence. Backend owners define policy; UI owners present the same results. Later integrations extend the original gate rather than introducing a parallel rule.

| ID | Requirement | Owners | Decisive check |
| --- | --- | --- | --- |
| A1 | System inventory and Doctor | B1b, U2a | A denied probe is not reported as a missing resource. |
| A2 | Execution isolation | B1b, U2b | Effective bindings, mounts and access agree with the reviewed policy. |
| A3 | Resource estimates | B2c, B3a, B4a/b, U5a | Context and concurrency changes recalculate fit; unknown is not zero. |
| A4 | Runtime acquisition strategies | B2b, U5c | A failed pull never starts an unapproved build. |
| A5 | Profile change impact | B2d, U5a | A rename does not trigger conversion; a live snapshot stays unchanged. |
| A6 | Adapter settings | B0, B2c, U2b | Unsupported combinations fail validation from either interface. |
| A7 | Drift detection | B1b, U2a | A replaced resource loses readiness without implicit repair. |
| A8 | Existing model discovery | B2a, U5b | Register an external snapshot without copying or taking ownership. |
| A9 | Offline operation | B1b, U2a | Local operations work with upstream access denied. |
| A10 | Startup progress | B3b, U3 | Container running does not imply model ready. |
| A11 | Client handoff and Pi | B3b, U3 | Two instances cannot silently redirect each other's clients. |
| A12 | Command preview | B3b, U5a | Dry run matches the redacted execution specification and starts nothing. |
| A13 | Profile portability | B3b, U5a | Import into a fresh store creates a draft, not an executing job. |
| A14 | Recommendations | B2c, B3a, B4a/b, U5a/b | Explicit overrides survive refreshed recommendations. |
| A15 | Update impact | B2b, B2d, U5c | Show affected profiles without switching them. |
| A16 | First-run guidance | B1b, U5a | A new offline user can register a local model without a wizard. |
| A17 | Preparation breakdown | B2d, U2b | Explain a missing optional asset and reuse verified inputs on retry. |
| A18 | Published image maintenance | B6 boundary, future release work | Refuse untrusted images now; gate publishing separately. |

## B0 — Establish the application boundary

### Archive source, not user resources

1. Inventory tracked files, untracked work and current checks. Capture failing preparation inputs and logs as **sanitized, minimal** CPU fixtures where available. If no reliable reproduction exists, obtain one from the operator; distinguish a reported failure from hypothesized failures. Do not run the old workflows on the workstation to collect evidence.
2. After explicit approval, move old application source, runtime trees, recipes, tests, assets, templates, generated docs and obsolete tool configuration into `legacy/` as a reference. No tag or working legacy install is required. Keep `.git`, license, local environment, new plans and project instructions in place. Replace active instructions and README to describe the new entry points. Retain authorship and licenses on extraction. Do not move unknown local files, models, credentials, caches or installations. No automatic archive deletion.
   - Until the archive move, `bash scripts/check.sh` retains static checks, generated checks and documentation tests. Slow application tests are opt-in via `bash scripts/check.sh --legacy-tests` or explicit pytest paths, never a prerequisite for planning or extraction. Default success is not evidence of legacy behavior.
3. Replace the root workflow and `scripts/check.sh` together. Pin discovery to active paths for Ruff, formatting, mypy, Pyright, pytest, typos, ShellCheck, documentation scans and generation. Validate the archive exclusion with a file inventory; moving files alone does not disable repository-wide checks. No imports, tests or release artifacts depend on `legacy/`. Keep CI active throughout the transition. Activate new generated checks when their generators land.
4. In that same cutover, remove the temporary `--legacy-tests` switch and restore `testpaths = ["tests"]` on the **new** tree. Retain applicable documentation tests and start with B0 package, CLI and contract tests. Require nonempty collection, prove a fresh test module is collected automatically and check that no collected paths are under `legacy/`. Keep the archive for reference, not as a runnable second installation.
5. Each lane ports relevant tests from this project or writes new tests for the new contract before implementing behavior. Preserve verified behavior with characterization tests. Reproduce a bug with a failing test rather than copying its behavior. Run focused tests while iterating and the full **active** gate at integration, not the archived suite. Add CPU coverage for success, refusal and recovery with each feature. Keep fixtures small and isolate temporary roots; never clone the entire repository per test when a minimal input tree suffices. Paths in the following table are relative to the reference root before or after relocation.

| Owner | Extract or adapt first | Evidence and boundary |
| --- | --- | --- |
| B1a | `scripts/preparation_jobs.py`, `preparation_recovery.py`, `writer_intents.py`, `lifecycle_locks.py` | Keep interrupted-writer and cancellation scenarios from `tests/test_preparation_recovery.py` and `test_preparation_lock.py`. Replace discovery across separate journals with one job and steps. |
| B1b | `docker_endpoint.py`, `docker_bindings.py`, `pinned_docker.py`, `serving_engines.py`, `serving_start.py`, `gpu_access.py`, `host_facts.py`, `container_process.py` under `scripts/` | Keep direct/cached access, exact create receipts, GPU identity and uncertain starts. Exercise `test_docker_bindings.py`, `test_serving_engines.py`, `test_serving_start.py` scenarios. |
| B1b/B3b | `scripts/doctor.py`, `readiness.py`, `launcher.py`, `pi_config.py`, `pi_json.py` | B1b retains read-only checks and serving protections. B3b ports the client merge safeguards. Exercise `tests/test_doctor.py` and `tests/test_pi_config.py` scenarios; eliminate last-launch-wins endpoint changes. |
| B2a | `scripts/strata_downloads.py`, `model_artifacts.py`, `local_artifacts.py`, `atomic_rename.py` | Preserve bounded resume, checksum and no-replace publication. Remove quantization-specific defaults and recipe-derived paths. Adapt artifact and concurrent-writer fixtures. |
| B2b | `scripts/build_runtime.py`, `upgrade_runtime.py`, `runtime_selection.py`, `runtime_inventory.py` | Retain pure build planning, compatible stable resolution, input fingerprints and family presentation. Drop repository revision, historical default, promotion and checkout identity. Test exact and moving targets independently. |
| B2d/B3a | `scripts/recipe_preparation.py`, `preparation_commands.py`, `preparation_runner.py`, `runtime_candidate_tests.py` | B2d owns the new planner. B3a extracts engine commands. Use old normal and candidate paths as competing test cases for the **same** prerequisites, not two new implementations. |
| B3a/B4a/B4b | `runtimes/strata/`, `runtimes/exllamav3-tabbyapi/`, `runtimes/radiance/`, `scripts/strata_mtp_pin.py`, `exl3_artifacts.py`, `radiance_models.py`, `radiance_settings.py` | Retain Dockerfiles, locks, hardware constraints, conversion, launch arguments and native layout tests. Replace recipe reads, hardcoded repositories and model pins only where their invariants have an explicit equivalent. |
| B3b/B4c | `scripts/model_smoke.py`, `scripts/baseline/{api,functional,vision,lifecycle,host,monitor,sampler}.py` | B3b owns API checks and lifecycle helpers; B4c owns sampling. Extract shared code first. Do not import the old performance runner, history or reporting stack. |
| B6 | `scripts/removal_safety.py`, `removal_journal.py`, `job_cleanup.py`, `job_history.py`, `candidate_disposal.py` | Adapt reference protection, admission guards and partial cleanup tests. Do not transfer worktree retirement or recipe-specific deletion policy. |

### Package and test the installed product

- Use the [PyPA src layout](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/) and [pyproject metadata](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/). One distribution, `src/llm_recipes/`, a thin `__main__.py` and `[project.scripts]` entry `llm-recipes = "llm_recipes.cli:main"`. Both entry points return the same exit status. Read the installed version with `importlib.metadata`, not Git. Avoid network, settings writes, driver probes and Textual startup on import or `--help`.
- Use [uv's build backend](https://docs.astral.sh/uv/concepts/build-backend/) subject to dependency approval. Separate runtime requirements, development dependency group, build requirements, tool environments and container locks. Generate the project lock with uv; never edit generated locks. Verify locked sync in CI. A wheel does not enforce a development lock; produce a hash-pinned runtime dependency set for supported release targets.
- Package small starter manifests, UI styles, migrations and templates inside the package. Load via [importlib.resources](https://docs.python.org/3.14/library/importlib.resources.html); materialize durable copies when a child process or mount must outlive a resource context. Keep large runtime bundles and weights outside the wheel. No path derived from CWD, `sys.path` patch or source checkout.
- Follow [pytest good practices](https://docs.pytest.org/en/stable/explanation/goodpractices.html): `tests/` outside `src/`, importlib mode, explicit fixtures, separate unit, integration, property, UI and distribution checks. Build a source distribution and wheel from it. Inspect both inventories and install the wheel non-editably in a fresh isolated environment outside the tree with no `PYTHONPATH`, Git, Docker, sudo or network needed at execution. Check CLI/module parity, packaged files, schema bootstrap from B1a onward and `--version`. An editable install is not this test.
- Keep `bash scripts/check.sh` as the single mandatory CPU entry point. Include Ruff check/format, typos, strict mypy, pytest, contract/import checks, packaging smoke, relevant helper interpreter checks, docs and ShellCheck. Test the Python 3.12 Strata helper closure independently of the 3.14 host. Use approved Hypothesis only in development. Review the [library decision gates](launcher-libraries.md) before adding dependencies.

### Freeze narrow contracts before splitting work

```text
src/llm_recipes/
  domain/            immutable identities, compatibility, preparation rules
  application/       use cases, commands, read models and boundary protocols
  infrastructure/    SQLite, filesystem, transfers, Docker, processes, hardware
  adapters/          strata, tabbyapi, radiance
  benchmarks/        provider contract and BetterBench implementation
  cli/  tui/         input, presentation and interaction only
  resources/         small installed package data
  bootstrap.py       concrete wiring and provider registration
```

Create only modules that have behavior. Domain code imports no infrastructure or UI. Application code takes dependencies explicitly; infrastructure implements narrow protocols. Only bootstrap selects concrete providers. Use typed immutable value objects, not mutable dictionaries shared with the UI. Use commands with explicit preconditions and read-only queries. Return typed failures with a stable reason, resource identity, safe detail and possible next operation; separate missing, unavailable, unsupported, changed and uncertain. Preserve causes without logging tokens, environment dumps or prompts. Validate untrusted data at ingress and invariants again at execution.

Freeze these public seams with small fakes in `tests/contracts/` and an installed-package smoke test. Use the same serializable values for CLI JSON and TUI view models, with explicit schema versions at persisted boundaries. These are responsibilities, not a requirement for one class per row.

| Contract | Required result or effect |
| --- | --- |
| `observe(scope, subject)` | Snapshot with stable keys, revision, time, freshness, access status and concrete blockers. No preparation or authorization. |
| `diagnose(scope, target)` | Read-only findings with severity, evidence, freshness, drift and a safe next action. |
| `describe_settings(adapter, release)` | Typed option descriptors with units, limits, dependencies, visibility and change effects. The adapter validates combinations, not the renderer. |
| `estimate_resources(request, facts)` | Per-device and host memory, peak disk, confidence, assumptions and optional recommendations. No changes to selected settings. |
| `compare(current, proposed, facts)` | Material differences and affected resources, including reuse, preparation, restart and verification consequences. Uses the same planner as preview. |
| `describe_connection(instance)` | Redacted client data and observed capabilities for one live, identity-checked service. |
| `resolve(request, facts)` | Exact compatible target or reasoned alternatives. No silent substitution. |
| `preview(request, snapshot)` | Immutable review with requested effects, resolved identities, steps, sizes, costs, warnings, required access, blockers and digest. No downloads or new jobs. |
| `approve(review, submission_id)` | Revalidate; atomically create one job with all approved steps, or return the original receipt, a changed review, a refusal or uncertain outcome. |
| `inspect_submission(id)` and `inspect_job(id)` | Distinguish absent, unknown, confirmed with detail and confirmed with history cleared. Report step progress, eligible recovery actions and output handles only when available. |
| `cancel`, `resume`, `retry_failed`, `reconcile` | Separate explicit commands with expected job revision, preconditions and narrow scope. No automatic replay of unknown effects. |
| `start`, `logs`, `stop`, `verify`, `benchmark` | Start produces exact instance identity; all later actions bind to that identity or an explicit reviewed temporary target. |

CLI examples to test: `llm-recipes models add`, `runtimes install`, `profiles create`, `prepare`, `start`, `instances logs`, `instances stop`, `verify`, `benchmark`, `jobs show`, `jobs cancel`, `tui`. Define positional IDs, options, exit codes and stable versioned `--json` error envelopes at B0. Keep human diagnostics on stderr. Provide preview and exact digest submission for automation, not a blanket approval of whatever resolves at execution. Noninteractive calls return actionable blockers instead of prompting.

### Required recovery contracts

Freeze R1–R6 at B0 with negative fixtures for each owner. The lead must verify each case at its integration gate and again at Wave 7. These are implementation requirements, not additional workstreams.

| Contract | First owner | Integrated proof |
| --- | --- | --- |
| R1: resource authority | B1a + B1b | B6 refuses cross-store deletion and competing claims. |
| R2: endpoint lifetime | B1a reservations, B3b clients | U3 exercises port reuse; B4c and U6 protect active consumers. |
| R3: upgrade compatibility | B1a schema | B6 restarts safely on either side of activation. |
| R4: unclaimed work | B1a | At 2.1 the lead wires `jobs resume` to B1a; race it against U2a for one admitted job. |
| R5: receipt retention | B1a | B6 and U6 distinguish cleared history from absent approval. |
| R6: independent runtime bundle | B2b | B3a resolves a staged Strata bundle with no repository access. |

## B1a — Durable state and execution

**Owner:** `infrastructure/database/`, `application/jobs/` and job runner. Model the following relationships before UI work depends on them:

| Records | Identity and references |
| --- | --- |
| Model → variant → files | Local UUID plus source authority and immutable revision where available. Variant records architecture, representation, quantization and complete shard set. Optional assets have roles such as draft and projector. Labels and paths are not IDs. |
| Runtime family → release → installation | Distinguish server adapter from inference engine. Record upstream version, bundle digest/interface, build inputs, target device class and installed immutable Docker image ID scoped to endpoint and daemon. Allow side-by-side installations. |
| Artifacts and edges | Content digests, verified bytes, location, ownership receipt, producer and input references. Derived identity includes source digests, converter/adapter version, inputs, flags and relevant device constraints. A computed cache key does not prove output integrity. |
| Profile → asset roles and runtime selection | Stable ID, editable name, revision, exact target release/bundle, role references, service and inference settings. Bind an installation explicitly when available. A missing build may satisfy the exact target, never silently change release or switch an existing binding. |
| Instance → resolved snapshot | Endpoint, daemon and full container ID, immutable image, launch snapshot and port bindings. Display name is only a label. Profile edits do not retarget active instances. |
| Managed endpoint → client bindings | Unique loopback address, transport and port within the host namespace, approved service configuration digest, current instance receipt, client keys and active consumer leases. A stopped service can still have a reserved endpoint. |
| Submission → job → ordered steps and attempts | Unique client submission ID and plan digest, resolved snapshot, claims, progress, cancellation intent, external receipts and outcome. Keep retry lineage, not permanent profile history. |
| Verification and reports | Bind evidence to exact configuration, feature checks, device, tool, time and output references. Expire stale claims of readiness when inputs change. |

**State roots.** Use unversioned XDG user config, state, data and cache roots under `llm-recipes`. Use one authoritative local SQLite database for the workstation. A small TOML settings file selects managed storage roots; keep models, bundles, logs and reports outside SQLite. Make large data storage independently configurable. Bind a store UUID and canonical root plus filesystem identity to active operations. Resolve explicit options over environment over config over defaults once per request. Do not silently inherit old `LLM_RECIPES_HOME`, `LLM_RECIPES_RUNTIME`, shims or old `~/llm-recipes` ownership. Explicitly registered existing files are read-only external references. Reject overlapping unsafe roots, changed mounts and symlink substitutions. Never create a replacement store just because a mount is missing.

**R1 — One resource authority.** Support a single managing user and store per workstation, not independent databases per data directory, launcher version or Docker context. Keep a stable host-local authority record and lock outside selectable data roots and versioned installs, independent of config and XDG overrides. Bind the canonical database path, file identity and store UUID under that lock at explicit initialization. Refuse a second writer database, including a copied database with the same UUID. A missing or conflicting registration, changed database or unprovable scope requires explicit recovery, not automatic reinitialization. Store relocation requires quiescence and explicit transfer. Independent users managing the same daemon or GPU are unsupported; do not infer exclusive ownership of external resources.

Every CLI, TUI, worker and cleanup process must establish this authority before registration, claims or destructive operations. Key Docker objects by daemon and immutable ID across endpoint aliases; use host device identity for exclusive GPU claims and canonical filesystem identity for shared files. Persist claims through interruption. Recheck scope, live consumers and ownership before removal. Unknown evidence blocks deletion. Test two databases, alternate settings and endpoint aliases against one fake daemon: refuse the second registration and competing exclusive GPU admission. If conflicting references exist, refuse removal from either store.

**SQLite policy.** Use [sqlite3](https://docs.python.org/3.14/library/sqlite3.html) with a local file, parameterized queries, separate connections per thread/process, bounded busy waits and explicit close. Set and verify [foreign keys](https://sqlite.org/foreignkeys.html) on every connection before opening transactions. With `autocommit=True`, issue SQL `BEGIN IMMEDIATE`, `COMMIT` and `ROLLBACK` explicitly for short contested writes; Python `commit()`/`rollback()` do not manage them in that mode. Check [transaction errors](https://sqlite.org/lang_transaction.html), including commit failures. Never hold a database transaction across downloads, builds, interactive input or Docker calls. Start with rollback journaling. Version ordered migrations, lock upgrades, check application/schema identity, validate a backup and test rollback of failed migrations. Reject a newer incompatible schema without writes.

**One durable operation, not a global workflow engine.** Store the exact approval, complete steps, target references and reservations in one transaction. A duplicate submission with the same digest returns the existing receipt; a different digest conflicts. On an interrupted response, query by the same key before resubmission. Unknown is not absent. Build plus verification must never degrade to build alone.

1. `queued → running → succeeded | failed | cancelled` is the normal path. Record `blocked`, `cancel_requested` and `needs_reconciliation` explicitly. Derive progress from actual steps. Keep failed, unstarted, skipped and uncertain outcomes distinct.
2. Start one bounded worker process per admitted operation, not a permanent daemon. Atomically claim via job revision and owner nonce. A second launch attempt cannot claim the same work. Handle the commit-to-spawn gap as queued, with explicit recovery. The UI can exit without killing an admitted job. No process may wait for an interactive prompt in the background.
3. Claim conflicting resources in stable order. Serialize writes to a digest, installation or port and exclusive GPU tests. Record intent before each external effect, then verify and commit its receipt. A filesystem or Docker change is not rolled back by SQLite. Heartbeat loss and stale PIDs are clues, not proof. Reconcile ownership and actual outputs before releasing claims or retrying.
4. Cancellation targets the owned live process group or positively identified operation. Never signal a persisted PID alone. Verify children and containers stopped before declaring cancellation. Preserve unknown outcomes, block conflicting work and expose a recovery action. Resume unstarted work only after revalidation; retry only confirmed failures under a fresh review. Do not replay already verified steps.

**R4 — Recover the commit-to-spawn gap.** Expose `resume_queued` eligibility only for a queued job with intact approval, no owner, no prior execution intent or effects, no cancellation request and valid reservations. `llm-recipes jobs resume ID` and **Resume queued job** revalidate the same immutable plan and request a worker for the same job. All workers, including a delayed original, must win one conditional claim against the expected revision before any effect. A losing contender returns the winning job status; it cannot execute. A failed spawn before claim leaves recoverable queued work. Changed inputs require a new review; uncertain ownership or effects require reconciliation, not another spawn. Test a crash after admission, then race CLI, UI and a delayed original: one job, one winning worker and each approved effect once.

**R5 — Preserve admission evidence.** Store a compact receipt keyed by store and submission ID independently of removable job rows. Keep the plan digest, original job ID, admission time and terminal disposition for the store lifetime. Check this receipt before treating a submission as new, even if its inputs changed or its details expired. Receipt and approval commit together. Clearing a terminal job marks the receipt `history_cleared` in the same transaction as removing its detail, with no cascading receipt deletion. The same ID and digest confirms prior admission without spawning; a different digest conflicts. An unreadable receipt store is unknown, never absent. Test lost acknowledgment → completion → history purge → lookup and resubmit, including a mismatched digest.

**Tests:** two real processes on a temporary database; duplicate submit, lost acknowledgment, contention timeout, crash before/after publication, schema mismatch, stale lease, cancellation during start and cleanup racing an active job. Assert durable observations, not method calls.

## B1b — Execution and hardware boundary

**Owner:** `infrastructure/{docker,hardware,processes}/`. Reuse validated Docker CLI and device probes. Resolve a supported local endpoint and daemon identity, effective access route, full image/container IDs, GPU identity and relevant ROCm capabilities. Distinguish absent, denied, interactive access required, unavailable and changed. Apply the approved endpoint and route to the **actual command**, not only its probe. Verify identity again on receipt. Bound reads and output, redact sensitive arguments, use safe argv and environment allowlists, and pass secrets outside durable plans. No startup privilege prompt, automatic sudo renewal or unreviewed endpoint switch. Direct access first; explicit foreground authentication only when necessary. If a detached worker cannot use the grant, stop at a durable boundary and offer a foreground continuation rather than prompting or assuming credential inheritance.

**Tests:** same-name different container, daemon change at execution, untrusted context, stale GPU selection, ambiguous create, missing executable, child cancellation and failed read that must not look like an empty inventory.

### Diagnostics, isolation and offline operation (A1, A2, A7, A9)

- **B1b owns `application/diagnostics/` and the execution policy.** `llm-recipes doctor [--profile ID] [--json]` inspects application and schema compatibility, configured storage, Docker, ROCm, GPU identities, driver access, device nodes, port conflicts and optional integrations. Add artifact, job, instance and client checks as owners land. Never create a database, acquire credentials, download, launch, reconcile or repair during diagnosis. Distinguish absent, skipped, inaccessible and failed checks. A missing optional tool is not an installation failure.
- Compare recorded and observed facts by identity. Report changed model content, missing images, unavailable mounts, replaced containers, hardware changes, stale client targets and unexpected served model IDs. Preserve the expected and observed values with timestamps. Only explicit reviewed commands may repair drift. Test stale evidence and a blocked inspection that cannot establish drift.
- Resolve a least-privilege policy per step and include it in review and approval. Downloads alone receive scoped acquisition credentials; builds can use only declared network inputs and isolated build secrets. Conversions default to no network, read-only inputs and a dedicated output area. Serving uses non-root identity, minimum verified GPU devices, read-only model and runtime mounts, isolated writable caches/logs, no implicit pulls and offline hub settings. Bind published APIs to host loopback only. Benchmarks use the approved service endpoint, not model credentials or writable weights. Exclude LAN serving initially.
- **Loopback publishing does not prevent egress.** Treat inbound bindings and outbound access as separate facts. Enforce network restrictions where supported and report limitations. Reject plans that cannot honor required isolation; do not apply a network-disabled batch policy blindly to a listening server. Test final argv, mounts, device scope, denied network and redaction for every adapter.
- `llm-recipes --offline` applies to CLI, TUI, subprocesses and resumed jobs. Suppress upstream checks, remote metadata, pulls, remote build inputs and tool updates. Allow approved local Docker access and loopback API calls. List exactly what is missing, with no fallback to online operation. A job that needs network remains blocked until separately reviewed under a suitable policy. Use a network-denying test fixture, including an empty cache and an already complete store.

## B2a — Model acquisition and shared storage

**Existing resources (A8).** Scan only user-selected directories or configured roots, including previous model storage and Hugging Face snapshots. Show candidate variants, missing shards, duplicate bytes and ownership before registration. Resolve provider-managed snapshot links only inside approved snapshot/blob roots; reject escaping links, cycles and changing targets. Bind the resolved content, not the branch name. Revalidate external bytes at use. Never move, repair in place, evict or delete external files. Test a cache shared with another application and a replaced blob.

**Owner:** `application/models/`, `infrastructure/{storage,downloads}/`. Accept a local path, explicit immutable HTTPS file set, or supported provider repository and revision. Catalog entries are optional starting points. Resolve metadata separately from payload acquisition. A local scan identifies the actual format, architecture, quantization, tensor layout and shards; do not guess from a filename. Separate unknown metadata from corrupt input. Do not execute code from model repositories. Default local registration to external ownership. Copying into managed storage is a separate reviewed effect.

Resolve remote refs to immutable revisions, exact file paths, trusted sizes and digests before approval. Report missing integrity information as a blocker, not successful verification. Apply the [provider trial](launcher-libraries.md#targeted-dependency-trials). Stage resumable partials under the approved store, validate range responses, enforce byte bounds, verify complete hashes and recheck the destination before atomic no-replace publication. Reject traversal, unsafe links, aliasing and incomplete shards. Verify a competing publication before reuse. Record durable evidence for the filesystem-to-database gap. Reuse content across profiles; never conflate content equality with ownership.

**Gate:** two profiles sharing one source, a local source changed after review, two writers, a disk-full failure, partial resume, corrupt cache, missing shard, moved mount and interrupted publication. A second successful prepare transfers zero payload bytes. Failed downloads cannot appear ready.

## B2b — Runtime sources and update comparison (A4, A15)

**Owner:** `application/runtimes/` and `infrastructure/images/`. Distinguish a runtime bundle, a registry image manifest digest and an actual daemon-local image ID. Track exact platform, architecture, release, build features and compatibility evidence. Reuse requires a complete identity match. A matching name, timestamp or mutable tag is insufficient.

**R6 — Local bundles land before the installed milestone.** B2b owns the local manifest schema, compatibility check, complete input inventory and materializer. Accept a separately staged local bundle with an explicitly trusted expected identity. Verify the interface, platform, relative paths, file types, modes, size and digest of every referenced input, including build context, serving helpers, templates and locks. Reject unsafe links, collisions, undeclared dependencies and missing files. Publish an immutable digest directory only after complete validation. Resolve every helper relative to that directory, never CWD, a checkout or an installed source tree. B6 owns remote delivery and updates, not this local path.

| Requested strategy | Resolve before approval |
| --- | --- |
| Automatic | Prefer a matching verified local installation, then a trusted compatible prebuilt image, otherwise propose a local build. |
| Prebuilt | Require the trusted matching published digest, already present or available for an explicit pull. Never substitute a build. |
| Build locally | Use the selected bundle and pinned build inputs. Show cache reuse and any required base pulls. Do not substitute a published final image. |

Bind the resolved strategy, transfer size or unknown size, inputs and access to the review. Check the selected manifest, platform and resulting image ID after pull. A failed pull offers retry or a **new** local-build review. No remote acquisition until trust verification is available. Test offline misses, wrong platforms, digest mismatches and a changed registry tag. Publishing images ourselves is not required.

Compare each installed version with the latest compatible stable proposal and list affected profiles. Differentiate current, available, pinned-only and cannot compare. At integration use B2d to compute per-profile artifact reuse, conversion, restart and verification impact. A comparison is read-only. Installing a version never switches a profile, changes a running service or deletes the old version.

## B2c — Resource planning and recommendations (A3, A6, A14)

**Owner:** `domain/{compatibility,capacity,recommendations}.py`. Consume B1b hardware facts and B2a/B2b snapshots. The B0 adapter contract describes stable setting IDs, data types, units, limits, defaults, prerequisites, standard/advanced visibility, descriptions and invalidation effects. Adapters supply native validation and specialized estimates. Use typed values, not executable expressions from catalogs. Validate unknown keys, conflicting settings and release-specific defaults on load and execution.

- Estimate without loading weights or starting an engine. Report per-device resident weights, KV cache for the requested context and concurrency, draft and vision assets, runtime buffers, offload, host memory, safety margin and peak staging space. Keep dedicated VRAM and system RAM distinct on the RX 9070 XT. Do not treat the download size as memory demand. Reuse the same query before acquisition, in the editor and at preflight.
- Label components as exact, calculated, measured or unknown, with assumptions, provenance, range and freshness. Avoid double-counting shared allocations. Unsupported layouts, hybrid caches and missing metadata must not produce a false fit. Separate a capacity warning from a proven incompatibility. Missing safety-critical facts still block execution. Test context, slots, cache precision, multi-shard inputs, optional features, concurrent allocations and unknown estimates with small fixtures.
- Rank only eligible variants and explicitly supported presets. Explain trade-offs and the source of each default. Apply a preset only on user selection; show the diff against user overrides. Save exact effective settings, not a moving preset. Tie any measured calibration to the exact model, runtime, device and settings. Never transfer tuning values from other hardware or promote BetterBench results automatically. Implement the first real estimator in B3a and extend or explicitly report unknowns in B4a/B4b.

## B2d — One preparation planner (A5, A17)

**Owner:** `domain/preparation.py` and `application/preparation/`. Runtime adapters describe capabilities and produce typed steps for resolution, build, conversion, serving and feature checks. They do not call the UI, edit profiles, acquire credentials, schedule jobs or reach into SQLite. Use standard-library graph validation and deterministic ordering. No general workflow engine. In parallel development use the B0 estimator fixtures, then integrate B2c before accepting the gate.

1. **Resolve intent.** Runtime-only builds need build inputs, not a model, a running GPU service or a GPU test. Model-only acquisition needs no runtime. Profile preparation combines only missing prerequisites. Verify is an explicit opt-in with exact test targets. Start checks readiness again and never silently prepares. A combined prepare/start must list both effects explicitly or leave Start as a separate action.
2. **Select a runtime.** Resolve latest compatible **stable** for a new selection using family-specific release rules; show the exact result and source. Do not select branch tips, beta releases or a different profile pin on refresh. Keep exact version selection and pinned-only capabilities such as Radiance where no resolver exists. Distinguish upstream unavailable, no compatible release and stale cached evidence. Permit approved offline use of a complete immutable installation.
3. **Evaluate compatibility.** Consider adapter/engine, release, architecture, representation, tensor layout, quantization, context, draft/vision, conversion route, device class, memory evidence and driver constraints. Return `compatible`, `preparation_required`, `unsupported` or `unknown`, with reason and remedy. Unknown critical facts block execution. Keep readiness of local artifacts and actual functional verification separate. A successful build is not a verified profile.
4. **Plan effects.** Expand selected features into prerequisites, deduplicate by exact identity, reject cycles and estimate peak space including partials, conversions and temporary copies. Show reusable inputs, missing downloads, conversions, build, temporary services, GPU tests, access requirements and final outcomes in **one review**. Unknown cost is not zero. Compute an ordered, versioned digest over material inputs and effects, excluding presentation, clocks and secrets.
5. **Bind future outputs.** A not-yet-built image or converted file is an output slot of a specific approved producer, not a mutable tag or arbitrary latest file. Bind its verified receipt once to that slot. Each consumer rechecks the resulting digest and provenance. Verify multiple selected profiles sequentially on the same image. Keep per-target results; additional targets require separate approval.
6. **Revalidate and execute.** Compare scope, profile revision, model files, settings, runtime closure, device, endpoint, access and claims at admission and just before effects. A material change requires a new review; never broaden work. Allow another writer's identical verified result to satisfy a step only when reuse was approved. Keep the original request and changed fields for review. No automatic profile switch, testing or persistent server start.

Example: a requested Strata profile uses a verified local GGUF, a missing projector and a missing image. The review lists the exact image build, projector acquisition and required conversion, plus GPU verification only if requested. An interrupted converter leaves the verified download and image reusable, not a completed conversion. Resume must not restart an ambiguous writer. A changed projector revision invalidates affected outputs, not unrelated model files.

**Change impact.** Project the same plan as a per-resource breakdown: required, missing, incomplete, verified, stale, disabled or unknown, with a reason and next step. Show source shards, tokenizer, template, conversion, projector, draft and runtime separately where relevant. Mark which results can be reused and which require repair. A rename alone must not invalidate artifact keys; a port change affects relaunch, not conversion. Context or feature changes recalculate capacity and invalidate only dependent results. Saving a profile is not authorization to execute its plan. Never rewrite a newer draft when an earlier job finishes.

**Gate:** parameterize that example across fresh, already prepared, corrupt, changed, interrupted and concurrent states. Include an MTP input, EXL3 source and optional feature disabled. Run identical resolution from CLI and UI contracts. Test no-op plans, unsupported combinations, stale approval, partial availability, deterministic order, worker restart and build-only independence. Bring a reproduced operator failure into this suite when available; do not claim the reported failure fixed from synthetic cases alone.

## B3 — Prove the first installed path

**B3a — `adapters/strata/` and `runtimes/strata/`.** Extract the build and serving closure, GGUF handling, packing and optional CPU projector and MTP pathways. Replace `recipe_config` with explicit validated inputs. Preserve source locking, required tensor checks, verified converter settings and Python 3.12 helper compatibility. Run the adapter contract against captured metadata and tiny artificial files, without weights or Docker. A text-only plan must not demand optional assets.

**B3b — `application/{profiles,instances,verification}/`, `cli/commands/`.** Implement create, edit, duplicate and remove profile references without deleting content. Use optimistic revision checks. Validate ports, settings, mounts and device choices. Start binds a resolved snapshot, rechecks preconditions and publishes a verified create receipt to the caller. Preserve service logs and exact endpoint information. Handle a timeout with possible creation as uncertain. Verify the expected served model and actual inference response, then only the requested supported capabilities such as streaming, tools or vision. Capture per-check outcomes; never replace verification with throughput. Tear down only a temporary service created and owned by the operation.

### B3b — Startup, client access and portability (A10–A13)

- **Runtime status.** Distinguish container creation, runtime startup, model loading, API availability and readiness to serve. Show a stage only with adapter evidence; otherwise report starting with elapsed time. A running process is not proof of a usable endpoint. Check the expected served model and surface mismatches. Bound waits, retain logs and classify timeout versus confirmed exit. Readiness checks are not full verification or benchmarks.
- **Connection descriptor.** Bind loopback URL, served API model ID, context and output limits, streaming, image, tool and reasoning capabilities to the exact instance. Distinguish configured, advertised, verified and unknown. Do not use a profile name as an API ID. Recheck before acting on a stale port. Generate redacted examples and machine output from the same facts used by verification and benchmarking.
- **Optional Pi integration:** `application/clients/` and `infrastructure/clients/pi/`. Preview the exact change separately from Start. Protect existing provider URLs, credentials, custom thinking settings and unrelated entries. Use stable per-binding keys or refuse a collision, including two instances of one profile. Recheck the file revision under a lock; back up privately and publish atomically. Test simultaneous edits, malformed JSON, missing Pi, stale endpoints and no change on cancellation. Offer discovery-based use instead of managing a file; never let two writers manage the same entry. Neither Node nor Pi is a launcher prerequisite.
- **R2 — Endpoint lifetime.** Before writing a managed client entry, durably reserve its normalized host port for the reviewed service identity, including model, image and effective settings. Keep the reservation across stops, restarts and uncertain client writes. Block reassignment to another service even if its API model ID matches. Explicit **Release endpoint** must detach all managed client references first; **Rebind…** requires a reviewed replacement and updated client configuration. Persist intent before file edits, reconcile uncertain edits under the client lock and release the old reservation last. Never silently free it on profile deletion or history cleanup. This constrains launcher operations, not unrelated host processes. If endpoint identity cannot be guaranteed, use identity-checked discovery or refuse persistent configuration; a static URL is not proof of identity.
- **Consumer leases.** Verification and benchmarking acquire a lease on the exact live instance and endpoint before requests. Block managed stop, replacement, release and rebind until consumers finish or cancellation is confirmed. Recheck identity on connection and invalidate results on observed replacement. Reconcile abandoned leases before reuse. Test A stopped with a Pi entry, B requesting A's port with the same served ID but different settings, an interrupted rebind and a concurrent stop during a borrowed-instance benchmark.
- **Command preview.** `llm-recipes start PROFILE --dry-run [--json]` renders the same resolved launch specification as execution: effective settings, exact image, devices, arguments, mounts, access, network and port mapping. Redact sensitive values before any rendering, logging or persistence. No side effects or credentials. A copied example bypasses managed lifecycle protections and is not an approval token.
- **Portable profiles.** `llm-recipes profiles export ID --output FILE` emits versioned, allowlisted JSON: immutable model and artifact references, roles, exact runtime release and bundle requirements, effective native and inference settings and hardware constraints. Exclude secrets, executable hooks, absolute paths, local IDs, ownership, weights, jobs and installation state. Represent a local-only file by digest and a user-resolvable role. `profiles import FILE` validates into a new draft, resolves local matches and shows missing inputs and incompatibilities. Never silently downgrade or substitute. Saving, acquiring assets and starting are separate decisions. Test round-trip in a second empty store, malformed versions, conflicting names, absent local files and credential exclusion.

**Integration gate:** run the first milestone and a negative variant with the checkout inaccessible. B3a supplies a separately staged Strata bundle; allow only the installed wheel environment, temporary state, bundle and synthetic model files. Use the real adapter and materializer, faking only external execution and hardware. Reject a missing helper, altered digest or incompatible interface before any executor call. Repeat this isolation test for both B4 runtime adapters. Edit the profile while its old instance runs, stop by immutable identity, replace a container under the same name and refuse stale actions. Test reinstallation with a queued job and no checkout. A fresh process must read the same profile and job, without replaying effects.

## B4 — Extend without redesigning the core

**B4a — `adapters/tabbyapi/`, `runtimes/tabbyapi/`.** Keep the TabbyAPI/ExLlamaV3 distinction. Verify native EXL3 layouts, compatible sources, conversion and draft inputs, native settings and API behavior. Prove missing or incompatible shards fail before a GPU job. Reuse the shared model and job services.

**B4b — `adapters/radiance/`, `runtimes/radiance/`.** Preserve supported exact builds, device checks, native settings and artifact validation. Declare reviewed supported variants and limitations as capabilities. Reject unverified combinations rather than claiming arbitrary model support. Neither runtime adds new planner branches keyed by model names.

**Both lanes:** run the same black-box adapter tests for build without model, compatible and unsupported variant, bad bundle digest, missing asset, launch arguments, observed endpoint and failed smoke check. Each owns only its adapter, runtime bundle and fixture subtree. Register providers centrally at integration.

### B4c — Replace Baselines with benchmark providers

**Owner:** `benchmarks/`, `application/benchmarking/`, `infrastructure/telemetry/`. Register provider implementations explicitly in bootstrap. Define `describe` (capabilities and supported presets), `plan` (tool, exact invocation, endpoint, requirements and effects), `execute` (through the shared job runner) and `read_result` (normalized outcome and native artifacts). Do not build a plugin loader or prescribe chat-specific fields for every future provider. Prove extensibility with a fake provider using different metrics and no HTML. No provider-specific branches in Jobs, profiles or SQLite schema.

- First provider: [BetterBench](https://github.com/GGZ14/BetterBench), with [v26.12.1.1](https://github.com/GGZ14/BetterBench/releases/tag/v26.12.1.1) and result schema 2 as a reference fixture, not a floating install. Verify licensing, origin, CLI flags, hashes and pinned transitive dependencies before distribution. Install in a separate user environment with explicit approval. Support absent and incompatible versions. No elevation, hidden install, self-update or dependency on its internal Python modules.
- An instance benchmark uses its exact live endpoint and served `/v1/models` identifier. A profile must select an exact matching instance or explicitly review a temporary launch, GPU use and teardown. Confirm streaming and usage support, context limits and sampling options. The Quick preset explicitly requests `run --decode --quick --no-update-check` with a validated `--endpoint`, `--model` and fresh private `--out`. Quick alone does not limit all phases. Show prefill depths and concurrency before larger runs. Do not quietly omit rejected parameters or send credentials to an unreviewed endpoint.
- Record provider/version, schema, preset, corpus, requested and completed phases, model/image/device identity, sample counts, units, token-count source, failures and native file references. Keep a small `benchmark.json` envelope, native `results.json`, optional HTML, independent `telemetry.jsonl` and redacted `execution.log`. Use fresh bounded outputs, not files from an earlier attempt. Validate report structure and finite metrics before display. Unrecognized schemas keep raw evidence but no invented normalized metrics.
- Distinguish complete, partial, failed, cancelled and unsupported evidence. Exit zero is insufficient. Report per-request failures, skipped stages and insufficient samples. Chunk counts are not authoritative tokens. Do not present estimated throughput as exact, saved sequential runs as paired A/B, or a successful benchmark as functional readiness. Defer paired runs unless comparable endpoints and independent resources are established.
- Cancel only benchmark-owned work. Check ownership and full identity before stopping a temporary instance. Never stop a borrowed instance, adopt an image or change a profile. A missing tool, aborted run or telemetry failure must not block normal serving. Make report export explicit and subject stored evidence to bounded retention.

**Gate:** simulate missing tool, bad installation, unsupported stream options, missing usage, partial report with exit zero, malformed or new schema, telemetry denial, changed endpoint, cancellation and export. Use synthetic or approved sanitized fixtures. Confirm actual endpoint compatibility per adapter only after authorized workstation tests.

## B6 — Safe cleanup and independent releases

### Resource removal

- Separate forgetting a profile, clearing completed Jobs, removing managed artifacts, removing an installation and uninstalling the application. No cascading model deletion. External files are never deletable through the launcher. Show reclaimable bytes once per physical object and explain shared blockers.
- Preview exact identities and references. Protect shared consumers, active and uncertain jobs, stopped and running containers, cached input required by recovery, unknown Docker state and unowned images. Recheck at execution, exclude new claims, persist deletion intent and reconcile each item after interruption. Never expand recovery beyond the approved set. Test a new reference or path replacement between review and approval.
- Bound completed-job logs and report retention by documented count/age/bytes. Expose export before cleanup. Keep R5 submission receipts independently of retention. Preserve ownership receipts and evidence needed for current resources even after job history is cleared. Protect admission against unresolved removals across restarts.

### Distribution and upgrade

| Artifact | Version and activation boundary |
| --- | --- |
| Launcher | PEP 440 release, wheel, source distribution, runtime dependency hashes and authenticated release manifest. Install into a user-owned isolated environment. No reliance on Git, local source revisions, Docker permission or a public package index for identity. |
| Runtime bundle | Versioned manifest plus complete build context, adapter-specific execution helpers, native defaults, dependency locks, upstream digests, checksums and supported application interface range. A bundle is **not** an image. Resolve every referenced file without a repository checkout. |
| Catalog | Versioned data with trusted provenance and schema. It can propose new releases and variants, never change an existing selection or supply arbitrary host commands. |
| Benchmark tool | Independent pinned environment and provider compatibility. Updating the launcher does not implicitly update the tool. |

Ship built-in **host** adapter implementations with the launcher initially. Execute only compatible bundle instructions understood by those adapters. Container-side helpers travel with their bundle. This permits new supported engine versions without reinstalling the launcher; a new host capability requires a launcher release. Stage and verify each artifact before activation. Authenticate release metadata through a configured trust root; checksums obtained solely from the same untrusted download do not establish provenance. Reject traversal, links, duplicate paths, missing files, oversized extraction and incompatible interfaces. Until verification is implemented, disable remote activation rather than trusting an unsigned feed.

Use versioned isolated environments, a stable entry point and a staged smoke check from outside the checkout. Detect a legacy or unrelated `llm-recipes` shim conflict and require explicit resolution. Do not overwrite it. Coordinate updates with running clients, active jobs and schema compatibility. Retain the previous working environment. Switch atomically only after validation. Test failed activation, restart and rollback. Never point old code at an incompatible database; require backward-compatible schema changes and refuse unsafe rollback rather than losing newer user data. Keep immutable runtime installations, profile selections, models and reports outside replaceable application directories. Explicit re-selection of a compatible installed runtime is sufficient; no promotion stack.

**R3 — A single upgrade boundary.** Require schema and write compatibility with both launcher versions throughout activation and the rollback window. B1a defines the compatibility range and enforces it on startup. B6 acquires a stable upgrade lock shared with client and worker admission, drains incompatible activity, verifies a backup, stages the new environment and checks the migration against both versions on a copy. Refuse incompatible upgrades before touching live state. Apply only backward-compatible transactional migrations, then validate and atomically switch the stable entry point. Defer destructive schema contraction until no supported rollback target depends on the old shape. Do not restore an old backup over newer writes.

Inject termination just after migration commit and just after activation. On ordinary startup the selected executable must open the database, preserve profiles, receipts and claims, and neither replay jobs nor require manual repair. Repeating an interrupted upgrade must recognize committed migrations. Test switching back after a new-version write, and reject an incompatible migration before commit. An incompatible cutover requires a separately designed recovery mechanism and is out of scope for this release.

### Published image maintenance (A18, deferred)

Before operating our own image channel, require dependency and vulnerability checks, documented exception policy, provenance and license review, exact platform-digest tests and explicit release approval. Reuse verified build evidence only for identical inputs; refresh security assessments independently. Do not add a scheduled build service, publish images or make this pipeline a prerequisite for local builds. B6 must still reject untrusted prebuilt sources.

## Wave 7 — Acceptance record

1. Run the full CPU gate serially from a clean environment. Verify distribution contents, offline installed startup, no legacy imports, all three adapter contracts, deterministic plan/review, resource admission, recovery and negative cases. Run [TUI acceptance](launcher-tui.md#acceptance-matrix) against the installed package. Record exact checks and unresolved failures.
2. Review packaging, SQLite boundaries, execution uncertainty, cleanup, authentication, accessibility and failure reporting independently. Repeat targeted checks and the integrated gate after corrections. Publish user documentation for install, paths, first profile, verification, benchmark, recovery, upgrade and uninstall. Avoid undocumented commands or dependencies on the archive.
3. Give the operator a separate opt-in checklist: install alongside existing data without taking ownership; build without a model; prepare a new compatible model and repeat; interrupt and recover; start, verify, benchmark and stop; test a second runtime version without changing the first profile; upgrade the launcher and reopen Jobs. Record per-engine actual outcomes, GPU identity and limits. Real downloads, builds, credential prompts, GPU tests, resource removal and publication require separate permission. Never report these as passed from CPU fixtures.
