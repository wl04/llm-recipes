# Recipe lifecycle: readiness, preparation, and local removal

## Goal and boundaries

Provide one lifecycle implementation for the launcher CLI and TUI:

```text
Inspect → Prepare → Ready → Start → Stop → Remove
```

Preparation is an explicit operation and a hard prerequisite for starting. Starting never builds images, downloads weights, converts models, or starts a preparation job. Successful preparation never starts a server. Do not introduce `start --prepare` or a combined TUI action.

Local removal leaves no recipe-owned local files or directories after success. Before deleting an artifact required by a retained recipe, transfer its storage or establish an independent retained reference inside the surviving recipe's normal directory structure. Never preserve an abandoned recipe folder merely to keep another recipe working.

Use the existing image builders, model preparation helpers, receipts, and serving operations. Keep interfaces separate from inspection, planning, and execution. A daemon, generic workflow engine, plugin framework, central content-addressed model store, and automatic host provisioning are outside this plan.

The launcher owns supported recipe lifecycle actions, including recovery. Users must not need internal Python, Bash, Docker, or filesystem commands to complete them. Host driver installation, model licence acceptance, credentials supplied by the operator, and repository development workflows remain explicit external boundaries.

## Existing integration points

| Component | Responsibility |
| --- | --- |
| `scripts/launcher.py` | Discovery, selected runtime resolution, launch options, process operations, and instance facts |
| `scripts/launch.py` and `scripts/tui.py` | CLI and TUI presentation |
| `scripts/doctor.py` | Read-only host, image, configuration, and preparation diagnostics |
| `scripts/build_runtime.py` | Pinned image build and optional GPU validation |
| Runtime preparation scripts | Downloads, conversion, validation, and preparation receipts |
| `scripts/model_artifacts.py` | Verified reuse through hard links, reflinks, and permitted copies |
| `scripts/paths.py` | Data and application roots |
| `scripts/command_hints.py` | Terminal-aware command and link highlighting |

The installed snapshot includes scripts, recipes, runtime build inputs, assets, and templates. Recipe preparation must work from that snapshot, not require a development checkout. Preserve the private interpreter boundary instead of relying on an unrelated `python3` on `PATH`.

Preserve existing `list`, instance `status`, doctor JSON, baseline result, and dry-run contracts. Extend shared checks without turning existing query commands into mutation operations. Consult current dependency documentation before implementation and obtain approval before introducing an external dependency.

## 1. Readiness contract

### Separate state dimensions

Represent these independently:

- **Recipe readiness:** whether the selected configuration has the prerequisites to start.
- **Operation state:** whether preparation, recovery, cleaning, or removal is running or interrupted.
- **Instance state:** whether a container exists, is loading, is serving the expected model/service, or has failed.

Use four aggregate readiness states:

| State | Meaning |
| --- | --- |
| Ready | Required preflight checks passed for the effective configuration |
| Needs preparation | Required image or model artifacts are absent or incomplete and a supported preparation action is available |
| Blocked | A known configuration, host, compatibility, or ownership problem prevents execution |
| Unknown | A required observation could not be completed |

Retain all individual findings; the aggregate state must not hide additional blockers or unknown checks. Findings carry a stable check identifier, status, scope, explanation, blocking relevance, observation time, and supported action identifiers. Preserve optional warnings and skipped checks rather than reducing the report to a failure count.

### Inputs and checks

Resolve one effective selection containing recipe identity, concrete runtime release, build/model/configuration fingerprints, image reference, data root, and launch requirements. Use the same selection for inspection, preparation planning, and starting. Include effective drafting and vision overrides, not only recipe defaults.

Check:

1. Host Docker availability, bounded noninteractive access, and required device accessibility.
2. Runtime definition, serving/preparation entry points, and configuration validity.
3. Image presence and available evidence that its identity matches the selected build inputs.
4. Required weights, preparation receipts, generated artifacts, and feature-specific model assets.
5. Launch-specific constraints such as instance identity and port availability immediately before execution; these observations do not reserve resources.

Docker authentication failure makes image availability unknown, not missing. Existing valid preparations are recognized even if created outside the launcher. A stored `installed` flag or completed job alone cannot establish readiness.

ComfyUI service readiness does not require an optional checkpoint. Workflow preparation/readiness identifies a particular workflow and its model requirements. An optional workflow failure must not become an unrelated service-start blocker.

Routine inspection is read-only: no directory creation, downloads, builds, repairs, containers, GPU kernels, or full weight rehashing. Share host checks across recipe reports and invalidate cached observations when selections or artifacts change. Show expensive integrity/GPU validation separately with its evidence and timestamp; metadata checks cannot certify memory fit or generation correctness. Image tags alone are not build identity.

### Starting

Start revalidates its effective prerequisites and refuses if a mandatory check is missing, blocked, or unknown. It reports the relevant separate action and exits; it does not offer to execute preparation within the start operation. Container acceptance is not service readiness. An explicit wait option may wait for adapter-specific readiness of the expected service/model, without launching a benchmark or generation test.

Keep the early start dry-run path: print the launch plan without accessing GPU devices, creating directories, or requiring a Docker probe. Preparation dry-run reports planned/conditional stages and unknown prerequisites without execution.

## 2. Explicit preparation

### Planning and execution

Preparation performs only approved missing or invalid stages:

1. Resolve the concrete selection and requested capabilities.
2. Inspect reusable artifacts and produce a plan.
3. Show image builds, network transfers, GPU conversion, estimated peak disk requirements, and unknown estimates.
4. Obtain approval for the plan; require explicit confirmation policy in noninteractive mode.
5. Execute dependency-ordered stages with progress and persistent logs.
6. Verify published artifacts and reinspect readiness.

Reusing valid local files is preferred to downloading or converting again. Preparation uses the selected pinned release and never implicitly upgrades it. Host Docker and drivers are diagnosed, not installed automatically.

[Launcher workflows, shared model sources, and runtime selection](launcher-workflows.md) targets fresh installs with one `models/<model-id>/` source directory per bundle under the data root. No legacy discovery or migration is required; recipe removal leaves `models/` untouched even for the last consumer. Prepare uses the recipe’s selected release; Runtimes can build another release without selecting it. Verification and adoption apply to a specific model, recipe, runtime and feature scope.

| Runtime | Preparation stages |
| --- | --- |
| ExLlamaV3 / TabbyAPI | Build/reuse the selected image; download/reuse target and source models; convert the draft when required |
| Strata | Build/reuse the selected image; download/reuse inputs; produce required target, draft, and projector artifacts |
| ComfyUI | Build/reuse the service image; independently prepare explicitly selected workflow assets |

The build CLI and launch discovery have different local-selection behavior. Extract a reusable build operation that accepts the resolved selection rather than blindly invoking the build CLI with a recipe ID. Build only image references associated with known build inputs; a missing unsupported image override is a blocker, not permission to substitute an image.

Persist build fingerprints and resulting immutable image IDs. Serialize builds targeting the same image tag and validate inputs before and after execution. Coordinate image replacement with its active consumers. Keep full GPU/image validation explicit and separate from routine inspection.

### Operation lifecycle and recovery

Use a small durable operation record with identity, effective selection, stage outcomes, owned staging paths, process/container identities, and log location. Label preparation containers and record their IDs so recovery can distinguish still-running work from abandoned files. Do not rely only on a PID or filesystem receipts.

Stream bounded progress events and retain full plain-text diagnostic logs. Show byte progress only when available. Never interpret a successful subprocess exit as sufficient proof of completed preparation.

On retry, reconcile process/container state and validate artifacts before resuming. Reuse completed compatible stages. ExLlamaV3 conversion requires explicit owned staging and publication/recovery handling because conversion refuses existing output/work directories. Do not delete arbitrary failed directories or modify shared payloads in place.

Cancellation must stop and confirm termination of owned execution before releasing protection or deleting staging. A timeout or unconfirmed container termination leaves the operation blocked for recovery. Failed preparation keeps recoverable evidence until an explicit recovery or removal action handles it.

No background daemon is required. On normal TUI exit during a job, offer to wait or cancel. After a crash, reconcile surviving jobs before allowing conflicting actions. Installed snapshot replacement must coordinate with active lifecycle operations so their scripts and build inputs cannot change underneath them.

## 3. Complete local removal and selective cleaning

### Meaning and scope

- **Remove recipe:** remove all recipe-owned local artifacts in the explicitly selected managed scope, after preserving dependencies of retained recipes.
- **Clean artifacts:** remove selected categories or runs without claiming that the recipe has been removed.

Removal includes recipe model data, conversions, partial preparations, exclusively owned logs and facts, baselines, recipe-specific operation state, and local selection/ownership records. It also includes ComfyUI inputs, outputs, workflows, settings, and other recipe-owned user data: list these prominently and require explicit destructive confirmation. Keeping such data is a selective clean, not a successful full removal.

The checked-in catalog, installed application definitions, authored experiments, and imported reports are not local recipe installation artifacts and are not deleted. Shared runtime images, runtime-owned build infrastructure, and genuinely shared caches remain separately managed resources; do not use a global Docker or cache prune. Identify retained shared resources in the preview rather than presenting their storage as reclaimed.

The default scope is one canonical data root plus explicitly registered owned paths. Show the root and any external owned paths before confirmation. Other installations or roots are not silently included, and success is scoped accordingly. Untracked external dependencies cannot be guaranteed safe by scanning one root.

Success requires:

- No recipe-owned directories, files, temporary transfers, quarantine folders, or per-recipe operation records remain in scope.
- No retained managed recipe references a removed path.
- Every affected retained preparation still satisfies its artifact contract.
- Shared ownership records are updated and the removed recipe is unregistered.

Shared lock infrastructure and aggregate lifecycle bookkeeping are infrastructure, not retained recipe payload directories. Remove recipe-specific job records after final verification. During interruption, retain the recovery journal needed to finish safely; report removal incomplete until recovery and cleanup finish.

### Artifact ownership

Track artifact identity, location, owning scope, consumer references, model/build fingerprints, and whether content is immutable payload or mutable user data. Reconcile recorded references against the filesystem under operation locks before mutation. Link counts do not identify consumers, and symlinks do not contribute to hard-link counts.

Use explicit ownership records for newly managed log directories. The latest `facts.json` alone cannot prove ownership of a reused directory's historical contents. Reconcile legacy/custom directories conservatively. An unresolved ownership conflict blocks complete removal; offer launcher-managed resolution or a clearly labelled selective clean, never silently skip it and report success.

Account for retained preparations, releases, trials, backups, and shared sources. Active trials or selection records that cannot be safely reconciled require an explicit launcher-owned trial resolution action before removal. Do not modify repository worktrees implicitly.

### Preserve surviving consumers

| Relationship | Required behavior |
| --- | --- |
| Existing hard link in a retained recipe | Remove only the departing recipe's directory entry; the surviving file already retains the payload |
| Independent copy or reflink | Preserve the retained file; no relocation is required |
| Symlink from a retained recipe into the departing recipe | Materialize a retained file at the consumer's normal path before deleting the source |
| Symlink owned only by the departing recipe | Remove the link, not an unowned external target |
| Unknown, external, cyclic, or unsupported reference | Block destructive execution until ownership and a safe preservation plan are established |

For materialization, prefer a hard link, then a reflink, then an explicitly approved verified copy. Several retained consumers may have hard links to the same immutable bytes, without depending on another recipe's directory. Never move a payload into an orphan holding area as the successful final layout.

Create shared hard links only for immutable payloads. Metadata and mutable user data require independent retained files; transferring them must not introduce cross-recipe writes through a shared inode.

```text
Before:
recipes/recipe-a/models/model.gguf
recipes/recipe-b/models/model.gguf -> ../../recipe-a/models/model.gguf

After removing recipe-a:
recipes/recipe-b/models/model.gguf
```

Keep consumer-visible model paths stable when replacing symlinks. Validate content against the consumer's expected identity and preserve or deliberately update relevant receipt metadata; verify the preparation contract afterwards. File and directory symlinks require explicit handling. Existing strict preparation helpers reject redirected artifact paths, so introduce a bounded migration/materialization path rather than passing arbitrary links through those helpers.

Consumers requiring reference changes must be quiescent. An untouched hard-link consumer need not be stopped solely because another link is removed. Never mutate a shared inode's payload in place.

### Removal execution

1. Inventory owned artifacts, managed consumers, relevant containers, jobs, and trials.
2. Produce an exact-path deletion and preservation plan, including additional space and logical versus estimated reclaimable size.
3. Confirm the full scope, especially baselines and user data. Noninteractive execution requires an explicit confirmation flag; it never bypasses safety checks.
4. Acquire coordinated locks, revalidate identities and the approved plan, and check all relevant running/stopped containers and writers. A changed scope requires replanning and renewed approval.
5. Establish and verify all retained references before deleting the original paths. Use staged, atomic publication where possible and journal recoverable cross-filesystem work.
6. Remove departing artifacts without following symlinks outside approved ownership boundaries.
7. Verify surviving preparations and absence of recipe-owned remnants; remove completed operation staging and records.

A preservation failure leaves the original payload intact. Deletion across multiple directories is not globally atomic: report completed, retained, and failed items accurately and retain recovery state after partial failure. Do not claim rollback or successful removal when cleanup is incomplete. Repeated removal/recovery must safely converge on the same final state.

Selective cleaning uses the same ownership, consumer-preservation, locking, and recovery rules for its chosen artifacts. It must not provide a way to bypass complete-removal safeguards by selecting weights or preparation files individually.

## 4. Concurrency and filesystem safety

Use one compatible cross-process locking protocol across managed starts, preparation, removal, cleaning, relevant baseline operations, upgrades, and installer activation. Include existing direct-script entry points that can write affected data; launcher-only locks cannot protect against those writers. Define lock ordering and keep lock files outside deletion targets.

Acquire locks before final reinspection and hold them across publication/deletion. Retained jobs and containers must remain accounted for after a parent crash. Serialize shared image builds and shared source changes. If relevant Docker state cannot be inspected, refuse destructive execution.

Canonicalize roots, reject traversal and unexpected redirected ancestors, and revalidate filesystem identity at mutation boundaries. Do not follow arbitrary symlinks during inventory/deletion. Support only verified reference transfers; ownership ambiguity is not permission to delete. Account for path replacement races rather than relying solely on an earlier string-prefix check.

## 5. CLI and TUI behavior

### CLI surface

Proposed command surface:

```text
llm-recipes readiness <recipe> [--json]
llm-recipes prepare <recipe> [--dry-run]
llm-recipes start <recipe> [existing launch options]
llm-recipes remove <recipe> [--dry-run] [--yes]
llm-recipes clean <recipe> --artifacts <categories> [--dry-run] [--yes]
```

Expose consistent data-root and supported effective-option selection. Provide launcher actions for workflow selection, verification, resume, cancellation, ownership resolution, and trial resolution without requiring internal script commands. Final option spelling must avoid conflicts with existing options such as `--models`, which selects a root.

Queries and previews never mutate. Plans distinguish observations from unresolved checks. Expected readiness failures, execution failures, cancellation, and partial removal have documented machine-readable outcomes and exit statuses; retain existing command contracts.

### TUI

- Show recipe readiness separately from running instances and active operations.
- Provide a details view retaining every check, warning, blocker, and available action.
- Keep Prepare and Start separate; explain unavailable actions and preserve launch-form values.
- Provide a dedicated operation view with stages, live logs, cancellation, and recovery.
- Provide separate complete-removal and selective-clean flows. Preview exact paths, transfers, preserved shared resources, and user-data loss before confirmation.
- Show ComfyUI service and workflow readiness separately.
- Share host checks, avoid expensive probes on refresh, and discard stale worker results using selection/generation identity.
- Never run interactive sudo inside a background UI worker. Provide a controlled reauthentication interaction and require nested preparation processes to remain noninteractive.

## 6. Shared output and actionable recovery

All scripts use a common semantic presentation layer for messages they own. Emit structured events/actions from operations; CLI and TUI render them independently. Do not encode recovery as shell strings for the UI to execute.

| Meaning | Terminal presentation |
| --- | --- |
| Ready, success, completed | Green with an explicit textual label |
| Current stage, progress, reuse | Cyan with an explicit textual label |
| Warning, attention required | Yellow with an explicit textual label |
| Failure, blocked | Red with an explicit textual label |
| Secondary detail, skipped work | Dim text |
| Important paths and selected values | Selective bold emphasis |

Colour is supplementary, not the only status indicator. Use automatic terminal detection and respect `NO_COLOR` and dumb terminals. Redirected logs and stored diagnostics remain plain; JSON never contains ANSI sequences. External subprocess output is identified and streamed without guessing severity from arbitrary text or forcing colour into stored logs. Preserve existing stdout/stderr and machine-readable script contracts.

Replace normal lifecycle command hints with supported launcher actions: prepare runtime/models, verify, resume, recover owned staging, reauthenticate, resolve dependencies, and remove/clean. CLI users invoke launcher commands; TUI users select actions. Neither needs to assemble internal commands or manually move preparation directories. Start only reports the separate required action and returns.

Keep URLs where useful. Host provisioning and other external boundaries receive precise explanations rather than unsafe automatic shell recipes. Developer checks, authoring, and Git workflows may retain command hints using the shared output policy.

## 7. Delivery sequence and acceptance gates

### Stage 1: shared inspection and presentation

Extract structured readiness findings and semantic output/actions. Integrate CLI readiness, TUI details, and strict start preflight while preserving query and dry-run contracts. Apply the shared output policy to script-owned messages without changing machine-readable formats.

Accept when effective-option checks agree across interfaces, optional ComfyUI assets do not block service start, unavailable observations remain unknown, and no query/start path performs preparation.

### Stage 2: preparation and recovery

Extract reusable pinned build execution and runtime-specific preparation dispatch. Add operation identity, progress, owned container tracking, compatible producer locks, staged recovery, installed-snapshot support, and explicit verification actions.

Accept when a fresh supported recipe can be prepared through either interface without internal commands; retries reuse valid work; interruption/cancellation are reconciled safely; and preparation cannot implicitly upgrade or start the recipe.

### Stage 3: ownership, preservation, and removal

Add ownership inventory, legacy reconciliation, retained-consumer materialization, complete-removal and selective-clean operations. Integrate all affected producers with the locking protocol before enabling destructive operations.

Accept only when successful removal leaves no recipe-owned remnants in scope and all retained consumers remain valid, including symlink and hard-link scenarios. Ambiguous ownership and partial cleanup must never report success.

### Separate follow-up scope

Shared image/cache garbage collection, a central model store, and background scheduling require separate designs. They are not prerequisites for safe recipe-scoped removal.

## 8. Validation

Follow TDD for implementation. CPU-only tests use temporary files, fake Docker/process boundaries, and controlled operation state; no normal test requires a GPU, model download, or network service.

Cover:

- Inspection nonmutation; effective options/root/selection propagation; unknown versus missing; optional assets; cache invalidation; stale TUI result rejection.
- Start refusal without preparation side effects; dry-run compatibility; instance loading versus service readiness.
- Image build identity, unsupported overrides, concurrent builds, changed inputs, installed interpreter use, and explicit GPU verification.
- Stage ordering, reuse, failure halting, retry, expired authentication, nested noninteractive execution, surviving containers, cancellation, and crash recovery.
- Hard links, reflinks, multiple symlink consumers, directory links, cross-filesystem approved copies, changed/corrupt payloads, insufficient space, receipt validity, and untouched consumer readiness.
- Legacy/custom logs, shared/unknown ownership, alternate roots, retained trials, stopped containers, all relevant writers, traversal and path races, failed transfers, partial deletion, recovery, and absence of leftovers after success.
- User-data confirmation, selective-clean versus complete-removal semantics, accurate space estimates, plain logs, terminal colour policy, JSON compatibility, and secret redaction.

Run `bash scripts/check.sh` for implementation changes and regenerate the tracked TUI screenshots when rendering changes. GPU/image checks, real downloads, conversion, server starts, and generation tests require explicit workstation authorization. Validate one full prepare/start/stop/remove cycle per supported runtime, including retained shared consumers, before declaring workstation support.

### Workstation validation status

| Check | Coverage |
| --- | --- |
| CPU regression suite | `bash scripts/check.sh` passed with 1,576 tests at `f3a224e`. |
| ComfyUI | Prepared the smoke checkpoint, generated cold and warm images, stopped the instance, and removed the isolated recipe. |
| Strata | Started from staged local weights, generated through the chat API, stopped the instance, and removed the isolated recipe. |
| TabbyAPI | Started from staged local weights, generated through the chat API, and converted a draft from verified local source files. The test instances and isolated recipe were removed. |
| Retained consumers | Recovered a removal that needed an approved local copy. A tokenizer symlink was materialized and a separate hard-linked file survived donor removal. Both hashes matched their receipts, and the surviving TabbyAPI recipe generated successfully. |
| Existing runtime images | The three local images passed offline GPU smoke checks on the AMD Radeon AI PRO R9700 (`gfx1201`). ComfyUI and TabbyAPI used the checkout's architecture-based checkers against the existing images. |
| Cleanup | The isolated validation root was removed. The shared projector survived recipe removal, the original model directories remained in place, and no test containers or unresolved creation records remained. |
| Fresh launcher install | The installer created a fresh prefix at `f5d364d`; the command shim listed the recipe catalog and the installed snapshot resolved the source trial registry. A weights-only data root retained the verified IQ4_XS and EXL3 bundles. |

Outstanding workstation checks:

- Retest the managed-directory permissions, preflight failure reporting, and retained-copy space fixes through the fresh installed launcher. These fixes have CPU regression coverage. In particular, check preparation and removal under umask `0002` without changing directory permissions by hand.
- Verify fresh locked image builds and download-based preparation from an empty root for Strata and TabbyAPI. The local reuse and conversion checks do not establish build provenance or cold download behavior; fresh builds and large downloads are outside the no-download validation scope.

## References

- [Launcher guide](../launcher.md)
- [Project instructions and machine roots](../project-instructions.md)
- [Baseline contract](../baseline.md)
- [ExLlamaV3 / TabbyAPI runtime](../runtimes/exllamav3-tabbyapi.md)
- [Strata runtime](../runtimes/strata.md)
- [ComfyUI runtime](../runtimes/comfyui.md)
