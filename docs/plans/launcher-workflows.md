# Launcher workflows, shared model sources, and runtime selection

## Decision

**Build by runtime; verify and select by recipe.** A new user installs the launcher, opens Recipes, prepares a recipe, and starts it. Prepare can build a missing image for that recipe’s selected release. The user need not visit Runtimes or know how to build an image. A user testing a newer engine goes to **Runtimes**, not Prepare or Configure launch. Building even a successful candidate changes no recipe selection.

**Reference source weights; own prepared outputs.** Two recipes using different compatible runtimes can refer to one verified source model bundle. Removing either recipe must not copy, relink, download, or delete the other’s source. Source sharing and image sharing are independent: the same model can feed two different builds, and one build can serve two different models.

Keep the **tested pairing**, not the implementation coupling. The published `runtime` reference in `recipes/<id>/config/launch.json` can remain: a small versioned reference does not duplicate an image or its weights. Three recipes using the same Strata build need one image but can have different model locks, draft requirements, and verification results. EXL3 weights do not become a valid Strata workload because both runtimes offer a text API. Do not introduce a floating `latest` default, compatibility ranges, a model database, a plugin system, or a new generic job engine.

## UI graph

| Current entry point | Ambiguity | Owner in the target UI |
| --- | --- | --- |
| Recipes → **s** → Configure launch → Start or Plan preparation | Launch is the only place to configure draft/vision for a preparation preview. | Configure launch only submits a start. Prepare has its own inputs. |
| Recipes → **p** → Preview → Prepare | Runtime path and image tag don’t explain *why* that version was selected. A missing image can look like an invitation to update. | Prepare labels the effective release and its origin. It can build exactly that release, never search upstream. |
| Upgrade script given a runtime ID | Which recipe happens to be installed can influence what gets built. A successful build is easy to mistake for a tested recipe. | Runtimes lists families, releases and explicit build variants without a recipe or data root. Recipe verification is a separate operation. |
| Recipes → **d** / **r**; Instances → logs / stop | A readiness observation and a running instance are different; starting a container need not mean the model has loaded. | Show actions for the active tab and selected row. Start performs fresh preflight. |
| Prepare and **j** → live job / history | Cancel, Close, and Reconcile can look interchangeable. | Show scope and job ID. Cancel requests termination; Close dismisses a view when safe; Reconcile checks a recorded operation, not a retry. |
| Recipes → **R** / **c**; Authenticate | Complete removal, selective cleaning, journal recovery and credential refresh do not authorize each other. | Keep distinct workflows and approval controls. Hide conflicting actions while recovery is required. Authenticate outside workers; never replay an approval. |

```text
Dashboard
  Recipes [recipe]
    d  Readiness           → inspect / refresh
    p  Prepare             → root + asset options → Preview → Run preparation → Job
    Readiness details      → show expected model path and verification status
    s  Configure launch    → serving options → Start → Instances
    c  Clean artifacts     → categories → Preview → Confirm clean
    R  Remove recipe       → Preview → Confirm removal
  Runtimes [family + build variant]
    Released build         → choose exact release → Preview → Build image → Job
    Latest compatible      → Check upstream → review exact candidate → Build image → Job
  Recipe runtime verification [recipe + built candidate + feature scope]
    existing upgrade CLI   → verify pairing → separate Adopt or Discard action
    adopted pairing        → explicit rollback
  Instances [instance]     → Open service | Follow logs | Stop instance
  Jobs [operation ID]      → inspect log | request cancellation | reconcile interrupted work
```

The verification branch is a supported **CLI handoff**, not a button that builds, tests and selects in one click. The first release need not add an adoption screen. Runtime build results identify the candidate and show how to test it against a chosen recipe. Do not present it as ready to serve. No upstream lookup, build, or start on navigation or refresh.

Prepare owns its data root, draft/vision preparation choices and ComfyUI assets. Configure launch owns instance name, context, port, monitor and its own serving switches. Both use recipe defaults; neither imports unsaved values from the other. Show effective settings and root on approval: preparing another root or a text-only configuration does not silently change Start. Keep public CLI options, including `--context`. Use specific action labels, visible field labels and keyboard navigation. A blocking message names the right entry point rather than embedding one workflow inside another.

## What is stored and resolved

| Boundary | Owns | Does not own |
| --- | --- | --- |
| Source model bundle | Exact source identity: revision and file claims for weights, tokenizer/config and any required sidecars. The location is separate from identity. | Runtime selection, per-engine packs, caches or ownership by a referencing recipe |
| Recipe definition | Stable recipe ID, required source bundle(s) and feature constraints, native configuration and serving defaults | Ownership of a shared model directory, container build instructions or a trial’s recipe directory |
| Prepared output and instance data | Packs, converted drafts and generated projectors belong to the preparation that produced them; logs and user output retain their existing ownership rules. | Authority to delete an input bundle or another preparation |
| Runtime release and variant | Adapter/engine, stack, source refs, dependencies, build inputs and resulting image identity/provenance | Recipe port, model selection, weights or model readiness |
| Published binding | Recipe → known release/variant, checked into the recipe manifest. Derive the family from the reference unless a real ambiguity requires another field. | A machine-wide engine default |
| Local binding | A guarded, explicitly adopted alternative for **one recipe**, with trial identity and verification evidence | A replacement recipe definition, or implicit permission to change another consumer |
| Resolved pairing | The recipe, effective runtime/adapter inputs, selection origin, requested features and applicable preparation/verification evidence | A new persistent catalog or a second copy of model data |

**Fix discovery, not just the UI.** In `scripts/launcher.py`, `discover_recipes()` can follow a local selection to a trial’s `launch.json` *before* it reads the recipe, then merge recipe and runtime fields. Separate reading the canonical recipe from resolving its binding. In an install, adoption must leave the installed recipe’s manifest, model locks, native defaults and root authoritative. Use only the proven runtime release inputs and any explicitly identified, verified pairing-specific preparation outputs from the candidate. Never substitute the trial’s entire recipe directory. Share the same effective pairing across readiness, Prepare and Start; their observations and commands remain separate. Show the selection origin in CLI and TUI.

**Target a fresh install.** Resolve the published pin or an explicitly verified local adoption created by the supported workflow. Rollback affects that recipe only. Do not migrate selections, split historical group trials, translate old journals or reconstruct missing metadata. If state cannot be interpreted safely, explain the blocker and leave it untouched. Inspection does not repair state or silently switch releases.

## Shared model sources

Use **one `models/` directory under the data root**, not separate `models/` and `weights/` directories. A model bundle includes its weights plus the tokenizer, configuration, index and other files required by its source lock. Preserve the locked relative paths inside each bundle.

```text
~/llm-recipes/                         # data root (LLM_RECIPES_HOME)
  models/<model-id>/                   # one source bundle per variant
  recipes/<recipe-id>/prepared/        # generated packs, converted drafts, receipts
```

The recipe specifies the source model ID and expected files. Two compatible recipes name the same ID to read the same directory. Distinct quantizations or coexisting revisions need distinct IDs; a folder name alone does not verify its contents. There is no per-machine bind/unbind step, fallback to a recipe-local source, scan of the backup, or automatic migration. Existing CLI data-root options still select the **parent** of `models/`.

- **Acquisition:** restore a complete source bundle to its expected path or approve preparation to fetch missing files there. Verify the lock or trusted source inventory before reuse. Coordinate writers to the same model and publish verified files; never silently replace a conflicting file. Restored, verified weights do not need another download. Optional draft or vision sources are requested only when selected.
- **Consumption:** mount source inputs read-only for preparation and serving. Keep writable cache, generated config and derived outputs outside `models/`. For example, the four IQ4_XS shards are source; the Strata pack is not. An EXL3 target’s tokenizer and index stay with its `.safetensors` shards. A runtime that cannot consume the source or a verified derived output is not compatible; do not create a private copy or link tree to make it appear so.
- **Removal:** recipe clean/remove and rollback never delete from `models/`, even for the last consumer. Treat unsafe aliases, links or unknown ownership as blockers. No cross-recipe donor transfers, reference counts, model deletion UI, database or background garbage collection. A user backup is outside the launcher’s scope.

## Independent build, scoped verification

1. **Discover runtimes directly.** Read the `runtimes/` family descriptors, released locks, and shared build inputs. The runtime CLI and TUI must list and build an exact release with **zero installed model recipes**, no selected recipe row and no weights. Do not pick a representative recipe behind the scenes. Use existing runtime descriptors and build functions rather than a second catalog.
2. **Resolve an explicit build variant.** If a feature changes build inputs (for example Strata engine options or MTP support), expose the required variant/profile for that family. Use release-defined inputs or ask for the missing build requirement; do not inspect downloaded model data to guess. Equal complete locks/build inputs may reuse a verified image by immutable ID; different inputs get different build identities even for the same engine tag. A recipe’s feature constraints are checked when pairing, not assumed because a tag matches.
3. **Preview a release or check upstream.** “Latest compatible” means a stable upstream candidate under that runtime variant’s rules, not a promise that every model works. Show refs, stack versions, held components, digest, resource needs or unknowns, and distinguish no change, a candidate, unsupported configuration, and lookup failure. ExLlamaV3 keeps the selected runtime’s TabbyAPI revision; ComfyUI keeps its AMD/PyTorch base. Reuse the existing resolvers; do not guess older engine releases on failure. ComfyUI may need `uv`: use disposable scratch and a private cache, clean up on failure/timeout, and report missing prerequisites. No worktree, job, selection, model write or persistent cache on lookup. `upgrade_runtime.py --prepare-only` stages a checkout and is not a preview.
4. **Build only the reviewed inputs.** In CLI interactive mode hold the plan in memory from preview to confirmation; dry-run output is not authorization. Changing inputs invalidates approval. Pin source identity and build closure; do not re-resolve a moved upstream tag on execute or retry. Use lower-level `build_runtime.py` operations, not the upgrader’s `--image-only` (which includes a GPU check). Under the build lock, verify any reuse and refuse conflicting destinations; do not retag the image Start relies on. Store the build result and job outside model trees. No model data root, smoke container, GPU probe, adoption, or model download is needed. Cancellation/recovery addresses the recorded build, not a synthetic recipe job.
5. **Verify one pairing at a time.** The build produces a durable runtime candidate key and immutable image ID. Only at verification choose a recipe, verified model source, features and data root. Check architecture/quantization and required features against the adapter; treat unverified runtime/model combinations as candidates, not supported pairings. Scope derived receipts and smoke evidence to the source identity, runtime/build inputs, preparation settings and tested features. Bridge that build result into the existing guarded trial procedures; a build record alone is not a recipe trial or permission to adopt. Emit a shell-quoted verification command bound to the exact candidate/source and prefix, then a resumable trial command bound also to the verified recipe, root and feature scope. Verification must not resolve latest again, rebuild an identical verified image, or overwrite a serving selection. Record scope: image check, model smoke and optional features not exercised must not be conflated. Gate adoption on the recipe’s required compatibility and evidence; if the scope is insufficient, report the missing check. Failure for recipe B must not invalidate recipe A’s passing result, replace its selection, or delete their shared image. Discard/rollback, cleaning and removal must respect all retained consumers.

The installed launcher is not a Git checkout. Preserve source/registry validation, immutable build IDs, trial and installation guards, journal semantics and verified receipts from [Recipe lifecycle](recipe-lifecycle.md). For upstream trials use the installer-recorded source identity and confirm the inputs match the snapshot; never execute a different checkout’s `HEAD` by accident. If the source has moved or inputs do not match, explain how to restore it. Independent pinned preparation remains available. Reuse existing storage and command paths; no fork of the CLI implementation in the dashboard.

## Ideas from AI Sandbox Factory

At [`ce17883`](https://github.com/kyuz0/ai-sandbox-factory/tree/ce17883342dfbfc806ab403e45125f6c587db3b2), the [container updates screen](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/ai_sandbox_factory/container_updates_ui.py) shares the CLI’s plan, shows effects and submits its reviewed revision. Use that pattern for runtime builds. The [user guide](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/README.md) gives a short first-run path and separates rebuild from ordinary use; the [profiles guide](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/docs/profiles.md) distinguishes maintained definitions from local customization. Keep those distinctions, not its profile system or combined create-and-start action.

## Phased delivery

The agent owns each stage end to end: failing behavior test → implement → independent read-only diff review → fix and re-review material findings → run targeted tests and `bash scripts/check.sh` → commit → push to `origin/main`. For a behavior-preserving refactor, characterize the existing contract before extracting it. Do not push a known regression, force-push, or hand intermediate verification to the operator. Preserve existing CLI entry points throughout. Use temporary installations and fake upstream/Docker/GPU services in tests. Update the guide, CLI help and generated TUI screenshots in the stage that changes them. Record commits, checks and workstation-only gaps in the handoff.

Deliver in the order below. Each numbered slice is a reviewable push, not a long-lived phase branch. Finish its acceptance gate before exposing the next capability.

Before switching layouts on the workstation, back up the complete source bundles outside the launcher data root. Development uses fixtures; restore the bundles manually only after implementation, then verify them before first use.

### Phase 1 — Use the final data layout (1)

**Slice 1.** Resolve source inputs under `models/<model-id>/` and keep recipe-owned outputs separate from day one. Update acquisition, preparation, readiness, serving and removal together for the supported adapters. Make the fresh-install path and restore locations explicit in the quick start. **Gate:** with tiny GGUF, EXL3 and ComfyUI fixtures, verify restored files in place, fetch only missing approved assets, fail on conflicting claims, and keep `models/` unchanged on recipe removal. Two concurrent consumers cannot race to overwrite a shared shard. No compatibility layer or move from an old layout.

### Phase 2 — Separate recipe actions and runtime choice (2–3)

**Slice 2.** Give Prepare and Configure launch independent options. Clarify readiness, jobs, recovery, clean/remove and authentication in their existing screens. Document install → Prepare → Start. **Gate:** edits revoke approval; Prepare can build a missing selected image without upstream discovery; Start cannot prepare/build. Exercise language-model and ComfyUI forms, focus, busy close, wrong tabs and stale callbacks. Close does not cancel; Cancel targets the job; authentication does not replay an approval.

**Slice 3.** Separate canonical recipes from runtime discovery and binding resolution. Readiness, Prepare and Start use the same resolved inputs; builds use exact locks. **Gate:** on a clean prefix, resolve the published pin, adopt and roll back a verified alternative for one recipe without changing another recipe or its manifest. Refuse unknown or conflicting state without rewriting it.

### Phase 3 — Verify sharing and removal across recipes (4–5)

**Slice 4.** Remove any remaining dependency on cross-recipe donor transfers in preparation and trial paths. **Gate:** first- and last-consumer removal, unsafe paths, active users, interrupted removals and recovery all respect the `models/` boundary. An unknown journal blocks mutation; the launcher does not translate it.

**Slice 5.** Verify two compatible consumers end to end: both recipes name model M; prepare and start both, stop both, remove A, then restart B. Inspect actual preparation inputs and serving mounts. Assert unchanged source bytes/file identities and no copies, links or downloads of M; distinct derived packs have separate writable paths and receipts. Include missing tokenizer/shard and unsupported architecture/quantization. Use small adapter fixtures if a second compatible engine is unavailable; do not claim live coverage from fixtures.

### Phase 4 — Build runtimes alone, then verify specific consumers (6–7)

**Slice 6.** Expose CLI runtime discovery and exact-release/upstream-candidate builds by runtime/variant, reusing build, provenance, lock and job primitives. **Gate:** a snapshot with runtime descriptors, **no recipe manifests and no model root** can list and build both paths against fakes. Cover equal/different build identities, concurrent builds, mutable tags, unavailable source/tools, destination collisions and interruption/recovery. No GPU, recipe writes, weight access or selection changes. Runtime-only builds technically need only phase 2; schedule them after the shared-source lifecycle to avoid changing build and ownership recovery together.

**Slice 7.** Connect immutable builds to recipe verification, hints, guarded adoption, discard and rollback. **Gate:** run the emitted commands from a temporary installed snapshot with nondefault prefix/root. Test both dimensions: two recipes share an image but only one passes verification; two compatible runtime bindings use one model source but cannot reuse incompatible prepared outputs or verification evidence. No re-resolution or duplicate image build. Failure or rollback of one pairing leaves the other ready.

### Phase 5 — Expose the proven workflows in the dashboard (8)

**Slice 8.** Add Runtimes for exact and upstream builds, job progress, and the verification handoff. Show model source identity, location, ownership and selection origin in Recipes, Prepare and removal previews; show the expected `models/<model-id>/` path without adding source-management actions to Start. **Gate:** headless runtime builds work with zero recipe manifests, then with multiple consumers. CLI/TUI agree on the reviewed inputs, job IDs and follow-ups. Opening or refreshing a view mutates nothing; edits revoke approvals. A candidate build leaves Start’s image unchanged. Finish user docs and screenshots here; no GUI-only domain logic.

### Final workstation verification

One operator pass after the staged pushes. Supply the exact commit, commands/keys, expected outcomes, disk/network needs and isolated roots. Test the normal first run without visiting Runtimes; prepare with an absent selected image, Start and Stop. Separately build an upstream runtime candidate with no staged weights or recipe selected. Verify it against a chosen recipe using the emitted command, confirm Start still uses the published selection, then test explicit adoption and rollback in isolation. After implementation, restore the backed-up IQ4_XS and EXL3 bundles into the documented `models/` paths and verify their inventories before preparing. Point two disposable recipes at the same verified model ID and test the phase 3 removal scenario: after removing A, B still starts with the same source files and without payload transfer or download. If two compatible installed engines are unavailable, report the real pairing tested and mark the second-engine workstation case unverified; CPU fixtures are not GPU evidence. Also exercise a second consumer of the same image without rebuilding where available. Use disposable roots for recovery and destructive checks; do not purge production weights or unrelated Docker images. Report CPU coverage separately from GPU/model behavior and note skipped feature scopes.
