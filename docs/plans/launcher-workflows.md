# Launcher workflows and runtime selection

## Goal

A new user can install the launcher, open the dashboard, prepare a recipe, and start it without building an image by hand. A user who wants a newer runtime can resolve and build a candidate from Prepare without changing what Start uses. Every control names one action, and each screen owns one workflow.

This plan extends [Recipe lifecycle](recipe-lifecycle.md). Read-only inspection and preview, explicit approval, isolated preparation, and guarded removal remain requirements. No automatic upstream tracking, host provisioning, generic job engine, new runtime store, or changes to Docker cleanup are in scope.

## Current UI graph and ambiguities

| Entry point | Current path | What is unclear |
| --- | --- | --- |
| Recipes → **s** | Configure launch → **Start** or **Plan preparation** | Planning is hidden in a form users open to launch. A failed Start can feel like the entry point to fixing readiness. |
| Recipes → **p** | Prepare → **Preview** → **Prepare** → live progress in the same modal | **p** uses recipe defaults for draft and vision; the form cannot edit them. Getting a different plan requires backing out and opening Configure launch. The screen title and execution button repeat “Prepare”. The root is unlabeled and the selected runtime appears as raw paths and tags with no explanation of why it was selected. |
| Recipes → **d**, **r** | Readiness report; asynchronous refresh | Readiness describes missing prerequisites but is not clearly distinguished from a current plan or a running-instance status. An old observation cannot approve Start. |
| Dashboard → **j** | Preparation history, logs, cancel, reconcile | Live cancellation is also on Prepare. “Reconcile” does not explain that it checks interrupted work rather than rerunning it. A shortcut that only works on the other tab can appear actionable but do nothing. |
| Recipes → **R**, **c** | Removal or selective clean → preview → confirmation, or reconcile an unresolved operation | These are distinct scopes and should stay distinct. Normal scope/action controls and recovery controls can compete for attention even though they cannot both apply. |
| Configure launch → **Start** succeeds | Instances tab → follow logs, stop, open service | Instance actions apply to the running instance, not the highlighted recipe. Start may return while the model is still loading. |
| Prepare/Remove → **Authenticate** | Suspend the TUI, authenticate, return | Authentication is a cross-cutting precondition, not a job or plan approval. The action must never retry, confirm, or resume an operation on its own. |

The [README quick start](../../README.md#quick-start) directs users to manual image and model setup even though the launcher can plan both. This makes the optional maintenance path look like a prerequisite.

## Target UI graph

```text
Dashboard
  Recipes [selected recipe]
    d  Readiness             → inspect / refresh → Back
    p  Prepare               → choose runtime mode and relevant options
         Selected runtime    → Preview preparation → Run preparation → Job
         Latest compatible   → Check for latest → review resolved candidate
                              → Build candidate image → Job
    s  Configure launch      → choose launch options → Start → Instances
    c  Clean artifacts       → choose categories → Preview → Confirm clean
    R  Remove recipe         → Preview → Confirm removal
  Instances [selected instance]
    Follow logs | Stop instance | Open service
  j  Preparation jobs        → select job → View log | Cancel job | Check recovery
  Recovery (when required)    → show operation + scope → Reconcile <operation>
  Authenticate (when needed)  → return to same screen; no action replay
```

- Prepare owns the data root, supported draft and vision switches, and ComfyUI asset selection. Configure launch owns context, instance name, port, monitor, and its own draft and vision overrides. Both initialize from the same recipe defaults; neither imports another screen’s unsaved values. A Prepare root override does not change the launch root (the configured data root). A text-only preparation does not turn off draft or vision for Start. Show the effective choices in both screens so this is visible. Share parsing and domain defaults, not screen state. Preserve the existing CLI options, including `--context`, and test any effect they have on preparation. Start rechecks the submitted options. Blocking messages name the direct action and shortcut without embedding the other workflow.
- Give each screen a visible title and labeled inputs. Show the recipe and relevant version, root or instance name at each approval. Use operation-specific labels, not a single control that changes from preview to approval or approval to cancellation. Keep live progress and history as views of the same job; Cancel carries the same job identity and meaning in either view. Reconcile checks or finishes the recorded operation; it is not Cancel, Retry, or a new deletion. Do not show contradictory actions when recovery blocks a new operation.
- Show shortcuts only where they apply, or explain why an action is unavailable. Keep existing keys where their meaning is unchanged. Provide a usable keyboard focus order at the supported terminal sizes. No work starts on focus, navigation, refresh, or dismissal.
- Approved candidate work from Prepare **builds the image only**. The progress view names the candidate and tells the user that the recipe selection is unchanged. Print the candidate key and exact follow-up to resume the existing upgrade procedure against that key, not to resolve another latest release. The upgrade procedure owns GPU and model smoke testing and explicit adoption. That path may start and stop a test instance; Prepare must not. No adoption or serving button in Prepare. Image build success is not evidence of GPU or model readiness.
- Candidate mode displays the configured data root and hides the preparation root override, draft, vision and asset controls. A candidate build does not require weights and does not write model data. If later smoke testing needs assets, the existing upgrade procedure reports what is missing. Bind the trial to the displayed root for later smoke testing and adoption. The result includes a shell-quoted resume command that selects the original source checkout/registry, runtime prefix, data root and candidate key even if the shell environment has changed.

## Runtime storage and selection

Keep the recipe's versioned runtime reference as its **published default**. The reference is small; the container inputs are already shared under `runtimes/<runtime>/releases/<key>/`. It binds the model recipe, serving configuration, runtime lock, and experiment expectations. Replacing it with a mutable global runtime per engine would hide compatibility changes, weaken reproducibility, and couple recipes that need different versions. There is no need to copy image or model bytes per recipe just to keep a pin.

| Layer | Purpose | How it changes |
| --- | --- | --- |
| Published recipe pin | Reproducible default for a checkout or installed snapshot | Reviewed recipe release update, then reinstall. |
| Local adopted selection | Explicit alternate runtime for this recipe, with verified preparation and trial identity | Existing guarded adopt/rollback commands; never a side effect of installation, deletion, or Prepare. |
| Latest-compatible candidate | Unselected trial with resolved refs, base image digest, stack versions, and a build key | Explicit **Check for latest** resolves inputs without persistent writes. **Build candidate image** stages the exact reviewed inputs and uses the existing build operation. |
| Built image and model data | Immutable image ID and provenance; weights and prepared artifacts governed by existing receipts | Existing builders, preparation, verification, and guards; no implicit reuse across incompatible locks. |

“Selected runtime” means the effective selection, with its source labeled (published pin or local adoption). “Latest compatible” means a candidate for the selected recipe from the existing stable-release and stack rules, not every upstream component’s newest tag, a prebuilt upstream image, or a hardware validation result. The check is not an exhaustive search back through older engines if the newest option cannot be used. Show the comparison against the effective selection, the resolved upstream refs and digests, and components intentionally held. For example, the ExLlamaV3 trial resolver retains the TabbyAPI revision while looking for ExLlamaV3, ROCm, and PyTorch releases. Show **Matches selected**, **Candidate found**, **Unavailable**, and lookup failure distinctly; never silently build the selected runtime after a failed lookup or promote a candidate on refresh.

Use the existing resolver for Strata, ExLlamaV3/TabbyAPI, and ComfyUI. ComfyUI keeps its AMD/PyTorch base pinned and may need `uv` to resolve changed Python dependencies. Resolve dependencies in disposable scratch space with a private, disposable cache; leave the source, prefix, data root, and normal user cache untouched. Clean up on success, failure or timeout. Report missing tools or timeouts rather than installing tools or falling back. Report lookup traffic separately from the build’s downloads, disk use (or unknown), and lack of model or GPU verification.

Unlike `upgrade_runtime.py --prepare-only`, **Check for latest** must not stage a Git worktree, write pins, create a job, or mutate the model root. Split the existing resolver from trial staging and reuse it; do not shell out to the upgrade CLI and parse prose. A confirmation binds the resolved candidate, recipe inputs, source identity, and build provenance. A retry uses the same pins; checking again may resolve a different candidate and invalidates prior approval. Do not resolve `latest` again at execution. Existing compatible trial/image reuse must verify identity, not just the tag.

In the CLI, use one interactive invocation: resolve, print the preview, then prompt to build that in-memory plan. A separate dry run is inspection only; it does not approve anything. Do not offer unattended resolve-and-build in this stage. An upstream tag moving after preview must not change the approved inputs.

Use the lower-level `build_runtime.py` planning and execution functions, not the upgrader’s `--image-only` mode (which runs a GPU smoke check). Use a distinct candidate destination; refuse a collision with a selected image tag or an existing image whose provenance does not match. Reuse an exact verified match by immutable ID. Recheck under the build lock so a candidate cannot overwrite or retag the selected image. Cancel or recover the build through its recorded job without implicitly discarding the trial.

The installed app is a snapshot, not a Git worktree. Use the installer-recorded source identity with the existing Git trial registry/guards; validate that the recorded commit and the installed input closure agree. Do not execute trial code from an arbitrary current checkout or silently substitute a different `HEAD`. Establish the smallest source pointer or registry support needed for a clean installed checkout, with compatibility for older snapshots. Missing/moved source, mismatched pins, or dirty inputs that cannot be proven to match get actionable guidance and leave ordinary pinned preparation usable. Keep the current CLI upgrade/adoption flow usable throughout.

## Ideas from AI Sandbox Factory

Read-only comparison at [`ce17883`](https://github.com/kyuz0/ai-sandbox-factory/tree/ce17883342dfbfc806ab403e45125f6c587db3b2):

| Observed | Use here |
| --- | --- |
| [Container updates screen](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/ai_sandbox_factory/container_updates_ui.py) shares a CLI plan, shows effects or a reason, and submits the reviewed revision when applying. Its update help distinguishes tested digest-pinned images and local builds; checking does not download images. | Share the same plan and pinning rules between CLI and TUI. Show what changes and what stays unchanged. Give lookup, build, and selection separate meanings. |
| The [user guide](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/README.md) gives a short first-use path and groups maintenance actions with the selected sandbox. Its rebuild flow builds before replacing a container. | Lead with the normal first-run path; make maintenance contextual and failure non-destructive. Build a trial without replacing any serving instance. |
| The [profiles guide](https://github.com/kyuz0/ai-sandbox-factory/blob/ce17883342dfbfc806ab403e45125f6c587db3b2/docs/profiles.md) distinguishes maintained software definitions from user-managed customization. | Label the published recipe and local adoption separately. Do not import its profile system, broader sandbox management features, or combined “Create and start” action. |

## Delivery stages

Run in order. Each stage is an independently usable change. The implementing agent owns requirements, regression tests, implementation, a fresh read-only review, fixes and reruns, commit and push to `origin/main`. Keep one writer per worktree. The reviewer checks the actual diff against this plan, safety boundaries, negative scenarios and the tests; the implementer resolves or documents findings and asks for re-review on material changes. Do not push on a failing gate, move a failure into a later stage, amend a pushed stage, or force-push. Track each stage with its commit, checks and any remaining workstation-only coverage in the handoff. No user walkthrough or approvals between normal stages; ask only if scope, safety, or a contract decision cannot be resolved from the plan.

| Stage | Implement | Gate before commit and push |
| --- | --- | --- |
| 1. Own the action at its entry point | Give Prepare independent controls for root, supported options and assets. Remove **Plan preparation** from Configure launch. Simplify headings, labels and focus. Keep pinned behavior only. Update first-run README and launcher examples now: install → Prepare (`p` or CLI) → Start, with manual image checks optional. | Headless tests prove the direct Prepare path honors draft/vision overrides, changing inputs invalidates stale previews and no action occurs before approval. Edits to draft and vision in either screen do not change the other; Launch has no Prepare action and never builds. Test supported adapters and the no-image first-run walkthrough without Docker. Regenerate screenshots. |
| 2. Clarify dashboard state and recovery | Use the graph to fix tab-specific actions, readiness vs instance status, progress/history and conditional controls. Preserve distinct clean/removal and their authorizations. Keep reauthentication outside workers; make cancellation and reconciliation target the recorded job or operation. | Navigation tests cover selected and unselected rows, wrong tab, keyboard, focus and busy close. Verify cancellation vs recovery, removal scope and authorization, no automatic retry after auth, and no stale callback changing another screen or job. Update docs and screenshots. |
| 3. Make candidate lookup and execution reusable | Split read-only resolution from trial staging. Pin reviewed inputs, validate the installed source/registry, and expose interactive CLI preview and build of the exact candidate. Keep the current upgrader’s CLI and adoption semantics; reuse trial and build locks, provenance and job/recovery primitives. | Simulate upstream changes, unavailable or changed source, tag movement, destination collisions, missing tools, timeouts, concurrent changes, interruption and retry. No persistent writes on lookup; no GPU probe, model work, serving, selection changes or retagging the selected image on build. From a temporary clean install, run the emitted command in the recorded source/registry, prefix and root; reuse the built image by ID without resolving again, then test guarded adoption and rollback with fake smoke results. Document CLI and source requirements. |
| 4. Offer candidate build in Prepare | Add labeled **Selected runtime** / **Latest compatible** choice, explicit lookup, comparison and approval of a build-only job. Present candidate identity and the exact resume command in the result. Update docs and screenshots. | CLI/TUI parity on exact reviewed pins and follow-up commands, changing mode or inputs invalidates approval, and the default requires no upstream lookup. Test job logs, failure, cancellation, resume and recovery. Verify Start still resolves the original image and the emitted command targets the TUI job’s trial. |

For each behavior change, demonstrate the regression test fails for the intended reason first. Run targeted tests and `bash scripts/check.sh` before pushing each implementation stage. The suite and generated screenshots must run CPU-only, with fake Docker and release lookups where appropriate; tests must not need network, credentials or weights. Test install layouts in temporary roots, not the operator’s installation. No destructive changes to the user's data, Docker cache, or selected runtimes. A failed review or gate is an implementation task, not a reason to ask the operator to debug it.

### Final workstation verification

The operator performs one verification pass after the staged pushes, on the actual target host. The handoff specifies exact commands/keys, affected runtimes, expected results, required disk/network and the commit under test. Check the normal fresh install and pinned build with an absent image; exercise direct Prepare with text-only settings and Start separately, then Stop. Check latest-compatible discovery and an approved candidate image build, and verify that the original selection still drives Start. If testing promotion, use an isolated trial and verify smoke, explicit adoption and rollback as separate operations. Use a disposable data root for clean/removal and recovery checks; do not delete production weights or purge unrelated Docker images. Record what passed separately from skipped GPU, download or compatibility cases.
