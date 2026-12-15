# Runtime preparation and Jobs

**Proposal.** Keep the full recipe catalog in the installation, but show and routinely inspect only **My recipes**. In **Runtimes**, build the latest compatible stable release once, automatically prepare missing inputs and test only the recipes chosen for that run under one approval. **Build only** works with an empty library. Keep **Instances** and **Jobs** independent of library membership so users can always find running services, recovery actions and retained artifacts.

This plan proposes four workspaces rather than the three in the [dashboard usability plan](tui-usability.md#target-experience). The [launcher guide](../launcher.md) describes the shipping behavior.

## What the audit found

The source of friction is not a missing recipe-free builder. It is the difference between **building a candidate** and **making the pinned image available for normal use**. The current Runtimes tab does the first; Recipes can do the second. A successful standalone job does not satisfy a recipe looking for a missing tag, even when the user chose the same release.

### The release users see matters

A read-only comparison at `dc49caa` used canonical `discover_recipes(..., local=False)` and `plan_build` on each family base and release. Six manifests select four releases. These are catalog references, not observations of local adoption, image availability or GPU compatibility.

| Family | Canonical recipes | Selected release (short label) | Does the family base have the same build fingerprint? |
| --- | ---: | --- | --- |
| Strata | 3 | v0.2.28, ROCm 10.2.0 | No — base is v0.2.13-95-gdbb2d168 |
| ExLlamaV3 / TabbyAPI | 1 | v1.6.7, ROCm 10.2.0, Torch 2.15.0 | No — base is v1.6.6-tabby-8f92fac5 |
| ComfyUI | 1 | v0.46.0, ROCm 10.2.0, Torch 2.15.0 | Yes |
| Radiance | 1 | v2.9.0 | Yes; pinned builds only |

[RuntimeBuildView._reload_releases](../../scripts/runtime_build_tui.py) puts `default` first and falls back to it when the prior value is unavailable. It means *family base*, not *used by my recipes* or *latest*. In this checkout each base also matches one named release's build fingerprint. Show the named release prominently and label the base explicitly. Do not delete the base, rewrite manifests, or merge artifact paths based on this equality. Display the source release, not just `engine_version`: Strata's v0.2.28 descriptor reports engine version `0.1.75.0`.

### Lifecycle and dependencies

| Path | What happens | Consequence |
| --- | --- | --- |
| [Discovery](../../scripts/launcher.py) and [selection](../../scripts/runtime_selection.py) | `launch.json` names a runtime locator and launch defaults. The descriptor names adapter, engine and image. Installed discovery can apply a verified per-recipe selection stack; canonical discovery bypasses it. | Many recipes can consume one release. An adopted recipe may use a different immutable image, worktree and data root. A catalog reference is not a running instance. |
| [Recipe Prepare](../../scripts/recipe_preparation.py) | `plan_recipe_preparation` inspects recipe readiness. A missing buildable descriptor tag adds a build stage. A missing override or selected immutable ID cannot silently trigger a substitute. `prepare_recipe` holds the installation and exclusive data-root guards across the build and model stages. | An image-only request through this path depends on recipe configuration, options, model root and its blockers. A long build can block unrelated work at that root. |
| [Pinned builder](../../scripts/build_runtime.py) | `plan_build` uses family context plus selected pins. `execute_build` snapshots inputs, builds a temporary tag, checks the immutable ID, publishes the target tag, checks it and writes a receipt. The direct CLI also accepts `--version` without a recipe. Its optional GPU check runs **after** publication. | Reuse this mechanism for ordinary pinned preparation. Publication and GPU qualification are different outcomes. |
| [Standalone build](../../scripts/runtime_build_plan.py) and [job](../../scripts/runtime_build_jobs.py) | Exact and upstream plans add tracked checkout, registry, installation and frozen bytes to the shared build machinery. A guarded attempt produces an inspected, attempt-labelled ID, **no tag**. | Keep this path for evaluation. A historical success does not guarantee an image survived pruning. A retry can produce a different ID, including through live APT inputs. |
| [Trial](../../scripts/runtime_trial_status.py) and [verification](../../scripts/runtime_trial_cli.py) | Bind a successful build to one canonical installed recipe, installation and root. Check local inputs, prepare candidate artifacts, and run smoke verification. Adoption and rollback are separate. | A successful test for A says nothing about B. Missing inputs can send the user through [ordinary installed-recipe preparation](../../scripts/runtime_build_tui.py), potentially building a different image before testing the candidate. |
| [Upgrade CLI](../launcher.md#upgrade-a-container-runtime) | Can check an image without a model and evaluate a group of installed recipes. [A regression test](../../tests/test_upgrade_runtime.py) covers building once and resuming the saved group. | Reuse the distinction between image and model checks. Preserve the group trial and adoption contract independently of normal Prepare. |

## Recipe catalog and personal library

The [installer](../../scripts/install.py) copies the recipes into the application snapshot. The [dashboard](../../scripts/tui.py) schedules readiness checks for every discovered recipe, and [trial discovery](../../scripts/runtime_trial_status.py) examines the installed catalog for family matches. The [family upgrader](../../scripts/upgrade_runtime.py) infers local use from prepared artifacts. None of these tells us which recipes the user wants to manage.

| Scope | Authority | What it controls |
| --- | --- | --- |
| Catalog | Repository snapshot | Which recipe definitions are available, including historical entries. |
| My recipes | Local preferences | Everyday dashboard rows, routine readiness checks and suggested test candidates. |
| This run | Explicitly approved recipe IDs | Which recipes receive downloads, conversions and tests for this operation. |
| Resource ownership | Actual consumers, references and execution evidence | What must remain accessible and what can safely be removed. |

### Manage My recipes

```text
 Recipes    Instances    Runtimes    Jobs

 My recipes (2)                                 [+ Add recipes]
 Recipe                   Runtime          Readiness
 > Unsloth IQ4 XS         Strata v0.2.28   Ready
   Unsloth IQ3 XXS        Strata v0.2.28   Not prepared

 [Start]    Prepare…    Details    More…
```

- **First use:** show an empty library with **Add recipes**. On an existing installation without preferences, offer a one-time review of suggestions based on prepared data and verified selections. Do not enroll recipes automatically. Users can skip setup and build a runtime.
- **Add recipes:** browse the bundled catalog with search, engine filter, checkboxes and **Show archived**. Start with existing members checked. **Save selection** changes membership only; filtering must not deselect hidden rows. **Refresh catalog** rereads the local snapshot. No Git fetch, model download, build, verification or launch occurs. Installation updates bring new definitions into the catalog, not into the library.
- **Remove from My recipes:** stop routine checks and suggestions for that recipe. Re-adding it restores visibility without discarding files or changing its runtime pin. Keep **Clean artifacts…** and **Remove recipe data…** separate. Users can still inspect retained data and access cleanup from the catalog without adding the recipe back.
- **Archive in the repository:** use optional catalog metadata outside the fingerprinted recipe `config/` tree to distinguish `active` (default) from `archived`. Hide archived entries from the picker by default. Keep an existing member visible with an archived label until the user removes it. Archiving is not a personal preference, a deletion or proof that an old recipe can still run.

### Persistence and discovery

Store a versioned list of canonical IDs at `<runtime prefix>/preferences/recipes.json`, outside the replaceable `app/` snapshot, model data and runtime acceptance stacks. For example:

```json
{
  "schema_version": 1,
  "selected": [
    "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs",
    "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"
  ]
}
```

Validate IDs and save atomically. Missing preferences mean unconfigured; an empty list means intentionally empty. An unreadable or unsupported file is an error, not permission to select everything or overwrite it. Preserve membership across reinstalls at the same prefix. Mark missing or invalid members **Unavailable** with a reason rather than dropping their IDs or substituting another recipe.

Resolve library members by name **before** scheduling probes. Isolate failures by recipe in the dashboard and picker so an unrelated broken historical manifest cannot block healthy rows. Keep strict validation for execution, installation, rollback and cleanup. Preserve the full-catalog `llm-recipes list`, explicitly named CLI operations and the existing upgrade CLI contract. Do not use the upgrader's on-disk heuristic for new dashboard batches.

## Target interaction

### Runtime inventory

```text
 Recipes    Instances    Runtimes    Jobs (1 running)

 Runtime                 Local image      My recipes
 > Strata v0.2.28        Available        2
   TabbyAPI / EXL3 1.6.7 Available        0
   ComfyUI v0.46.0       Building         0           [View job]
   Radiance v2.9.0       Not checked      0

 [Build latest… ▾]    Prepare pinned…    Test existing image…    Details
```

### Build once, test several recipes

1. Choose **Build latest…** on a supported runtime. This explicit action resolves **Latest compatible stable** against the selected tracked baseline. The adjacent **▾** offers **Build pinned…** before any network lookup. Show the baseline, resolved release, source revision, held components and any skipped releases in the review. Opening the tab or changing the highlighted row never contacts upstream.
2. Choose **Build only**, or select one or more recipes and choose **Build & test N**. The same review lists required repairs, downloads, known sizes, unknown costs and GPU use. One approval covers the displayed work. No visit to Recipes, Prepare or Jobs is required. Show progress in place and offer **View job**.

```text
 Build Strata                              Baseline: v0.2.28
 Source: (●) Latest compatible stable    ( ) Pinned release…
 Resolved: <release>  ·  <commit>           [Pinned inputs]

 Test my recipes       ~/llm-recipes [Change]   [Select all 2]
 [x] Unsloth IQ4 XS       Create CPU projector
 [x] Unsloth IQ3 XXS      Fetch MTP tensors, prepare draft
 [Browse other compatible recipes…]

 One image · shared downloads counted once · 2 GPU tests in order
 No recipe will switch runtimes.
 [Build & test 2]     Build only     Back
```

- **Latest** means the newest compatible published stable tag, not the `main` branch, a prerelease or Docker `latest`. Reuse [stable_release_tags and resolve_latest_runtime](../../scripts/upgrade_runtime.py). Skip only proven incompatibilities. Stop on network or metadata failure; offer the local pinned choice, never a silent fallback. Compatibility is a build-time assessment, not a guarantee that any model will pass.
- **Pinned release** selects exact tracked inputs without an upstream release lookup. Label what is in use and where verification is current. A pin alone does not mean tested. **Test existing image…** reuses an eligible inspected candidate by immutable ID rather than rebuilding a previously tested release. **Prepare pinned…** supplies a missing published tag for everyday use. Neither action follows upstream. Radiance exposes only its supported pinned operations.
- **Test selection** is optional. Initially list only compatible members of **My recipes**, unchecked unless the user came from a specific recipe action. **Select all** checks only the displayed eligible library members. **Browse other compatible recipes…** adds explicit one-off targets without changing membership. Show all chosen targets in the review. An empty library, unavailable catalog or invalid test root must not block an otherwise valid **Build only**.
- **Results** show build status independently from each recipe's outcome: `Image built · 1 passed · 1 failed`. Offer **Retry failed** on the same image after a fresh review of remaining work, and **Use for this recipe…** only for current passes. Never adopt, start a persistent server or run a baseline automatically.

### Everyday actions

Aim for **two actions from a selected row with valid defaults and credentials**. Choosing a different release or a set of recipes adds selections, not separate approval screens. Count mouse activations or equivalent keyboard actions.

| Goal | Action 1 | Action 2 | Result |
| --- | --- | --- | --- |
| Build a candidate without recipes | **Build latest…** | **Build only** | One untagged candidate. No model data or GPU needed. |
| Prepare a published release | **Prepare pinned…** | **Build image** | Supply the missing reviewed tag. No recipe, data root or adoption. |
| Prepare a recipe with defaults | **Prepare…** | **Prepare** | Reuse or build the selected pinned image and prepare required artifacts. Never switch to an upstream candidate. |
| Check a runtime | **Check runtime…** | **Run check** | Model-free GPU check only. It does not replace recipe verification. |
| Clean selected jobs | **Clean up…** | **Confirm cleanup** | Remove only reviewed, eligible items. Show protected items and reasons. |

- **Runtimes is an inventory.** Enumerate descriptors and releases independently of recipe discovery. Prioritize releases used by **My recipes**, including effective installed pins. Keep other releases discoverable even with an empty or broken catalog. Library counts are not ownership counts. Show exact locator, stack, tag/ID and source in Details.
- **One review per decision.** Show scope and side effects above the fold. Replace [review → Build image… → another confirmation](../../scripts/runtime_build_tui.py) with one explicit approval. Recalculate the review after edits and invalidate approval after authentication or scope changes. Keep replacement, adoption and removal separate.
- **Jobs is a destination, not a required step.** `j` from any dashboard tab opens the same view unless typing. A row's **View job** selects that exact job. Show active work and unresolved work before history, with kind, target, state, stage and one relevant action. Keep scope and log output available. Preserve selection and log scroll across refresh. `Esc` goes back; it never means cancel. Provide visible actions, keyboard focus, `?` help and text status independent of color.

## Architecture decisions

### Share the image operation, not the selection policy

```text
Runtime family + release → descriptor + lock + family context → BuildPlan
  ├─ Pinned preparation → inspect ID → publish reviewed tag → receipt
  │                       └─ recipe Prepare can reuse a verified match
  └─ Candidate approval → untagged attempt → inspect ID and attempt labels
                          └─ recipe + root + locks → trial smoke → explicit adoption

Either inspected image → optional model-free device check
```

1. Use a small resolved runtime value for family, locator, source/pins paths, adapter, engine and declared image. Accept it from either the runtime catalog or an already-resolved recipe. Keep `Recipe` as the launcher-facing contract. Do not rediscover a recipe inside image planning, add a second manifest, or treat adapter and engine as synonyms.
2. Extract a read-only pinned-image decision: **available**, **missing/buildable**, **unverified**, **conflict**, or **inspection unavailable**. Reuse `plan_build` and `execute_build` for the pinned path. [Label inspection](../../scripts/recipe_preparation.py) maps no label and an inspection failure to the same warning. Distinguish them; preserve the existing unmanaged-image policy for the CLI. Never silently retag a candidate or rebuild a missing adopted ID.
3. Keep the standalone `RuntimeBuildPlan` as the stronger **candidate approval**, not a prerequisite for ordinary installed builds. Preserve the checked source, registry, install stamp, platform, frozen input bytes and attempt labels. Neither a matching tag, build fingerprint, job ID nor displayed readiness alone authorizes use. The output identity is the inspected image ID on the applicable daemon. Do not infer equal outputs from equal build inputs.
4. Separate capabilities. Pinned preparation covers the four shipped families. [Standalone planning](../../scripts/runtime_build_plan.py) supports Strata, ExLlamaV3/TabbyAPI and ComfyUI. Preserve [Radiance's stricter daemon and device checks](../runtimes/radiance.md); do not enable latest lookup, trial or adoption by adding it to a family list. Keep ComfyUI service, smoke and workflow assets distinct. Keep release-specific draft conversions and model receipts outside the shared image.
5. Compose recipe Prepare from the image decision and the adapter's artifact plan. Preserve the single reviewed workflow, fresh Start preflight and separate selection stack. Initially retain the existing combined job and lock order. Only narrow the data-root lock after proving the transition from image to model work revalidates the approved snapshot, selection, root, image ID, removal blockers and model inputs. If the image succeeds and model preparation fails, show both facts; do not undo a shared image.

**Publication boundary.** The direct builder can replace a tag. Add a missing-only policy for ordinary preparation. Under the [installation and image guards](../../scripts/lifecycle_locks.py), inspect before building and again immediately before tagging. If another writer supplied a verified match, reuse it and report its actual ID; do not claim the competing output as this attempt's build. Stop on conflict or uncertain inspection. Recheck the published ID and persist provenance before reporting success. Locks coordinate only one prefix. Inspection and Docker tagging are not an atomic compare-and-set against other prefixes or external writers. Require exclusive management of the target tag for this workflow; report observed drift rather than attempting automatic repair.

### Automatic preparation for recipe tests

Freeze the reviewed target IDs at approval. For example, if two of three Strata recipes belong to the library and only one is checked, prepare and test **one**. A library edit must not expand or shrink an approved job. Resume uses its saved targets and revalidates the scope; it never recomputes targets from the library, catalog or model directories.

The [trial preflight](../../scripts/runtime_trial_status.py) reports missing inputs. The [trial runner](../../scripts/upgrade_runtime.py) prepares from local files. Strata already supports [verified downloads and conversions](../../runtimes/strata/scripts/prepare_models.py) and [local artifact reuse](../../runtimes/strata/scripts/reuse_artifacts.py). Connect these operations rather than parsing error strings or opening the installed recipe's full Prepare screen.

1. **Plan before approval.** Describe each prerequisite as reuse, fetch, derive or blocked. Bind the review to the build plan digest (or existing job, attempt and image ID), installation, canonical data root, selected recipes, their locks and enabled features. Deduplicate shared inputs by verified source identity, not filename. Show downloads once and list recipe-specific conversions separately. Do not silently change drafting or vision to make a test pass.
2. **Build independently.** Keep recipe choices out of `RuntimeBuildPlan`. Record the approved test list and repair scope alongside the build reference. Bind the tests to the successful attempt's inspected immutable ID. Never resolve upstream again during execution or retry. A failed build starts no repairs or tests. Show the related stages under one Jobs entry, preserving each operation's own progress, logs and recovery evidence.
3. **Repair automatically.** Fetch only missing approved sources in a separate network-enabled preparation stage. Verify locked revisions, sizes and hashes as applicable. Keep candidate conversion and smoke verification local-only. Do not build the installed runtime just to fetch assets. Reuse preparation guards, staging, logs and recovery; do not mutate shared files in place.
   - **CPU vision:** reuse a verified projector or create it from the locked BF16 source, fetching the source first if absent. Verify the resulting projector before publication.
   - **MTP drafting:** reuse compatible verified output or cached tensors. Otherwise fetch the approved pinned tensors once, verify them, and produce the candidate's draft artifacts. A donor receipt alone does not prove the files are usable. A downloader revision mismatch is incompatibility, not a missing file.
   - **Other inputs:** apply the same rule to required weight shards, EXL3 sources and ComfyUI smoke assets. Do not fetch unrelated workflows. Missing files are repairable; conflicting files, unknown integrity or a newly required download outside the approval need an explicit resolution or revised review.
4. **Recheck and continue.** Validate inputs and scope under the owning guards, then run the existing single-recipe [attachment verifier](../../scripts/runtime_trial_cli.py) sequentially for each selected recipe. Preserve independent worktrees, smoke evidence and results. Continue after an isolated recipe failure only when the previous test has stopped safely. Stop on cancellation, scope drift, shared image failure or uncertain GPU/container cleanup. Mark unrun tests separately. After interruption, reconcile before resuming; never repeat a successful build just to retry a recipe.

### One Jobs view, separate execution contracts

- Start with **Build** and **Preparation**. Read the existing journals; do not introduce a daemon, global queue, database or generic retry operation. A recipe build stage is part of its preparation job, not a second build row. Display trial evidence on its candidate until verification has an independent durable execution contract. Keep removal recovery in its existing guarded workflow.
- Key a row by `(kind, prefix, checkout if applicable, job ID)` and track the selected attempt separately. Recipe preparation and the proposed pinned builds are prefix-scoped. Only standalone candidates require a checkout and prefix. Share the resolved scope between tabs rather than reading another tab's editable field at action time. Ignore stale asynchronous results.
- [Build listing](../../scripts/runtime_build_jobs.py) sorts identifiers, reads approved plans and skips invalid or foreign entries. [Preparation listing](../../scripts/preparation_recovery.py) propagates read errors; [its UI](../../scripts/preparation_tui.py) sorts by creation time. Report partial failures separately from empty results without exposing other scopes. `BuildJob` has no creation timestamp. Use deterministic grouping and **time unknown** for older records, not UUID order as recency. Avoid rereading every frozen plan on each log tick; refresh the selected job and bound log reads.
- Route cancellation and reconciliation to the owning backend. `cancel_runtime_build` reads the current attempt by job ID. Pass the displayed attempt ID from Jobs and require the backend to reject a mismatch before it requests cancellation from that attempt's waiter. A request is not a confirmed stop. Candidate retry reuses approved bytes only if still valid; preparation retry needs a fresh preview. Keep `jobs --json` and `build-runtime` CLI contracts unchanged. Do not turn tolerant UI listing into a safety check for writers.
- Move ownership of active work out of modal screens before allowing **Hide progress**. [Quit guards](../../scripts/tui.py) inspect screen types and the build view today. Keep an application-level busy check for owned work, including before an ID is published. Hiding is not detaching from the process. Keep attached verification open until exit unless cancellation and recovery are designed and tested separately.

### Clean up jobs and their artifacts

Check consumers across the installation, including recipes outside **My recipes** and archived recipes. Removing a recipe from the library never authorizes deletion. Keep their running instances, job history, disk usage, recovery actions and rollback dependencies visible independently of the library.

Offer **Clean up…** for one selected job or a checked group, with a shortcut to select finished jobs. Preview what will be removed, what stays and why, plus estimated reclaimable space. Count shared files once and mark unknown Docker layer savings as unknown. Use one confirmation for the exact selection. Never clean automatically on completion.

| Choice | Eligible after validation | Always protect |
| --- | --- | --- |
| Clear history | Finished, unreferenced job records and logs. Hide a protected finished row from normal history without deleting its evidence; offer **Show archived**. | Active, interrupted or unreconciled jobs, retry/resume evidence still in use, and any record needed by a trial or rollback. |
| Remove leftovers | Job-owned scratch, copied attempt build contexts and verified abandoned staging that no operation needs. | Shared weights, model caches, published runtime tags, user files, unrelated Docker resources and required provenance. |
| Discard unused candidate | Explicit opt-in for a proven job-owned untagged image, clean trial worktrees, trial records and exclusively owned candidate outputs with no remaining consumers. Show that resuming those trials will no longer be possible. | Active and predecessor selections, other jobs or trials, running or stopped containers, mounted files, modified worktrees, shared artifacts and unknown ownership. |

[Rollback reads the successful build record](../../scripts/runtime_trial_cli.py) even if the image is gone. Clearing a row must never break rollback. Track ownership at creation and retain the minimal evidence needed to find leftovers until cleanup finishes. For older jobs lacking proof, report the blocker rather than guessing by path or age. Cleanup must not implicitly roll back a recipe.

Use a read-only preview and a guarded, recoverable deletion operation. Revalidate job/attempt identities, writer leases, trial and selection references, paths, Docker identity, labels and actual consumers immediately before deletion. Reuse applicable [removal safety checks](../../scripts/removal_safety.py), not the recipe deletion scope. Block uncertain items, never force removal or run a global prune. Delete supporting evidence last. Interrupted cleanup must resume only the approved scope and report remaining items.

## Code cleanup with evidence

| Priority | Finding | Action and protection |
| --- | --- | --- |
| High | [Pinned](../../scripts/build_runtime.py) and [standalone](../../scripts/runtime_build_jobs.py) paths splice arguments at `command[3:3]`. | Centralize Docker argument assembly for IID file, labels and platform. Test tagged versus untagged output, attempt labels and APT refresh. Keep publication, waiter and recovery policies distinct. |
| High | [Diagnostics](../../scripts/doctor.py) and [preparation](../../scripts/recipe_preparation.py) duplicate `_exl3_prepared`; [smoke](../../scripts/model_smoke.py) repeats the release-key rule. | Share one pure path rule. Test base, explicit release and adopted pin. Do not merge different verification strengths. |
| Medium | [Direct `--recipe` builds](../../scripts/build_runtime.py) load every canonical manifest. [Selected reuse](../../scripts/recipe_preparation.py) rereads the descriptor for `plan_build`'s own default. | Scope discovery to `name=recipe_id, local=False` and use the descriptor default for a selected pin. Test an unrelated malformed recipe, unknown ID, wrong family and missing immutable override. |
| Medium | Two job pickers, two refresh paths, identical `_preparation_closed` and `_removal_closed` callbacks in [the dashboard](../../scripts/tui.py), and the stale quit hint **Runtime jobs**. | Retire the picker shells, duplicated refresh/selection UI and tab-dependent routing after coverage moves to Jobs. Keep the trial view and operation-specific actions. Update help, tests, guide and screenshots together. |
| Low | [`is_process_current`](../../scripts/preparation_jobs.py) has only [test callers](../../tests/test_preparation_jobs.py) in this tree. | Remove only if not a supported import. Preserve PID reuse and reboot cases against `identify_process`. Never replace waiter termination evidence with a PID comparison. |

No whole execution module was established as unused. Keep Textual event handlers, container entry points, existing journal readers, checkout-only/reinstall trial handling and upgrade helpers. Static reference counts alone cannot prove these are dead. The [project conventions](../project-instructions.md#launcher-conventions) should include the documented Radiance pair when the capability matrix is updated.

## Staged delivery and exit criteria

Each stage can ship independently. Start each behavior change with a failing CPU test. Preserve current CLI output, saved selections and readable historical records throughout.

1. **Introduce the bundled catalog and My recipes.** Add the local picker, persisted membership, archive filter and scoped readiness checks. **Exit:** choose two of three Strata recipes; only those two receive routine checks. Cover first use, existing-install suggestions, intentionally empty and invalid preferences, reinstall, newly published and missing members, and a malformed unselected manifest. Removing and re-adding a member preserves its data, selection and running instance.
2. **Make Jobs first-class.** Add the fourth tab and a shared view of the existing stores. Reuse backend-specific details and actions. **Exit:** `j` works from every dashboard tab without intercepting typing. Test equal IDs in different scopes, missing checkout, corrupt history, stale refresh, interrupted work and reopening a job after removing its recipe from the library. A stale cancel action for attempt A cannot cancel retry B. Update [the Instances shortcut test](../../tests/test_tui.py) deliberately.
3. **Make latest-stable builds the primary action.** Default candidate builds to Latest compatible stable, with an exact pinned alternative. Collapse redundant confirmation and move progress supervision to the application. **Exit:** no network on navigation, no stale approval or focus theft, no unsupported Radiance modes. Build with an empty library. Verify offline pinned lookup, hide/reopen progress, quit guards and retry without a fresh upstream lookup.
4. **Build once and test chosen recipes.** Combine approval, automatic input repair and sequential verification for a new or existing candidate. **Exit:** with two Strata members and a third historical recipe on disk, select both members, approve once, build once, repair a missing CPU projector and MTP, and obtain two independent results. Fetch shared sources at most once. The third recipe receives no work unless explicitly added for this run. Test one-off selection, library edits during resume, disabled features, incompatible revisions, unexpected downloads, partial failure and retry without adoption.
5. **Clean up finished work.** Ship history and scratch cleanup first, then opt-in candidate disposal. **Exit:** clean multiple jobs without losing records or images needed by an unlisted recipe or rollback. Test unused candidate disposal, stopped containers, dirty worktrees, missing ownership evidence, a retry racing cleanup and recovery without widening the approved scope.
6. **Prepare pinned images independently and reuse them in Recipes.** Add the inventory, shared command construction, missing-only publication and optional device check. Record pinned-only builds as prefix-scoped operations, not fake recipes or attachable candidates. Test versioned readers before writing new records. Auto-preview recipe defaults and keep one preparation journal for compound recipe actions. **Exit:** with no catalog or checkout, prepare an installed pinned image without model data or a GPU, reopen Jobs and recover interruptions. Preview two selected recipes against the shared image without rebuilding. Test tag conflicts, concurrent publication, pruning, device checks, adopted exceptions, optional ComfyUI assets, Radiance and failure after image success. Consolidate EXL3 paths and scoped discovery. Treat lock narrowing as a separate follow-up with race tests.
7. **Evaluate repository synchronization only if needed.** Keep installation updates as the catalog distribution mechanism unless independent updates become necessary. Before adding a fetch action, define source trust, revision pinning, launcher/runtime compatibility, review and rollback. A remote catalog update must never enroll recipes, change runtime selections or start work automatically. This stage is optional and does not gate stages 1–6.

**Release validation:** Run Textual Pilot scenarios with mouse and keyboard at 80×24 and 60×20. Check focus, resizing, failed inspection, log scroll and the two-action paths. Ask an operator to add two recipes, build the latest compatible Strata release, test just those recipes with missing inputs, retry one failure and clean the unused candidate without consulting documentation. Record wrong turns and approvals. Regenerate affected SVGs with `.venv/bin/python scripts/generate_tui_screenshots.py`, run `bash scripts/check.sh` and obtain independent review. Real builds, downloads, device checks, smoke tests, adoption, rollback and deletion require explicit workstation validation.

## External design evidence

| Source | What to borrow | What not to assume |
| --- | --- | --- |
| [Krew](https://krew.sigs.k8s.io/docs/user-guide/quickstart/) and [Hugging Face Collections](https://huggingface.co/docs/hub/collections) | Separate catalog discovery from personal curation. | Adding a recipe is a preference, not package installation or a model download. |
| [Ansible targeting](https://docs.ansible.com/ansible/latest/inventory_guide/intro_patterns.html) and [Helm deprecation](https://helm.sh/docs/topics/charts/#deprecating-charts) | Distinguish per-run targets from inventory and repository lifecycle metadata. | Neither inventory membership nor archival status authorizes execution or cleanup. |
| [AI Sandbox Factory — work while a job runs](https://github.com/kyuz0/ai-sandbox-factory/blob/main/docs/usage.md#work-while-a-job-runs) | Hide output, reopen from the owning row, show step counts and a global running count. | Its terminal job list resets on reopen. Keep this project's durable history and recovery. It manages coding sandboxes, not model qualification. |
| [AI Toolbox Cockpit](https://github.com/kyuz0/ai-toolbox-cockpit#toolboxes) | Engine installations and model/GPU profiles are separate; multiple profiles share an engine image. | Do not copy implicit first-launch downloads into Start. |
| [LM Studio runtimes](https://lmstudio.ai/docs/cli/runtime/runtime) | Listing, obtaining and selecting a runtime are distinct operations. | Do not replace per-recipe acceptance with one global active runtime. |
| [Docker Model Runner](https://docs.docker.com/ai/model-runner/get-started/) and [Docker Desktop Builds](https://docs.docker.com/desktop/use-desktop/builds/) | Separate engine and model lifecycles. Give active work, history, logs and provenance a stable destination. | A build record is not evidence of present-day readiness. |
| [K9s commands](https://k9scli.io/topics/commands/), [Textual input](https://textual.textualize.io/guide/input/) and [CLI Guidelines](https://clig.dev/) | Show contextual keys and help, respect focused inputs, use predictable escape behavior, give immediate progress and a concrete recovery action. | Shortcuts supplement visible controls. A spinner alone cannot explain a blocker or a long-running stage. |
