# llm-recipes: TUI implementation plan

**Open on Profiles.** A user can choose a model and runtime, see what is missing, approve one preparation job and start when ready. A user who only wants to build an engine can go directly to Runtimes without selecting a model. Jobs is where long operations can be inspected, cancelled or recovered, not a mandatory stop between views.

Use this plan for the new application rather than implementing the recipe-based routes in `launcher-improvements.md`. Retain its 17 interaction requirements, adapted below. The [backend plan](launcher-backend.md) owns resource identity, policy, execution and the [combined delivery schedule](launcher-backend.md#one-schedule-for-both-plans). See the [library assessment](launcher-libraries.md) for dependency choices. No additional dashboard, Settings tab, benchmark workspace, Baselines, ComfyUI or global workflow state machine.

Follow the [original implementation policy](launcher-backend.md#original-implementation-policy). Build our own views, interactions, tests, styles and examples with public Textual and Rich APIs. External products inform requirements, not screens to recreate. Use the [feature acceptance index](launcher-backend.md#feature-acceptance-index) for A1–A18; these IDs are distinct from the 17 interaction requirements below.

## Delivery and ownership

The UI occupies **one of the three shared implementation slots** in waves 1–3 and 6. It occupies all three in wave 5. Do not run a separate three-agent UI team alongside backend delivery. A fourth agent may review a frozen change read-only. Integrate and run heavyweight checks sequentially. Use the backend plan's isolation, review, permission and test-first rules.

| Wave | Owner and exclusive paths under `src/llm_recipes/tui/` | Inputs and exit gate |
| --- | --- | --- |
| 0 | Lead: action vocabulary, IDs and `tests/contracts/` fixtures | Agree B0 command, query, approval, access, recovery, report and snapshot shapes. Specify key bindings and expected outcomes before writing widgets. |
| 1 | U1: `app.py`, `navigation/`, `components/`, `styles/` | Build the shell, contextual bar, layout and generated registry against B0 fakes. Prove all roots reachable, compact behavior, action parity and safe return. |
| 2.1 | U2a: `observations/`, `diagnostics/`, `workspaces/jobs/` | Use B1 state and access contracts. Prove offline and blocked reads, drift, job progress and restoration after restart. |
| 2.2 | U2b: `reviews/`, `settings/`, shared resource pickers | Use frozen 2.1 snapshots and B0 adapter fixtures. Integrate B2c estimates and B2d impact; prove revised review and unknown submission handling. |
| 3 | U3: `workspaces/instances/`, `logs/`, `connections/` | Exercise Instances → Logs → Back first. Add startup and client handoff with B1 identity fixtures while B3b lands. Gate on a real application receipt, not a hand-built name. |
| 4 | No separate UI lane | B4a–c own the three slots. Supply provider-specific fixtures through the published contracts. Resolve contract gaps at integration, not in view code. |
| 5 | U5a: `workspaces/profiles/`; U5b: `workspaces/models/`; U5c: `workspaces/runtimes/` | All depend on the same integrated B4 revision and U1–U3 components. Each owns its route declarations, scoped styles and `tests/tui/<workspace>/`. Run independently against fixtures; integrate and test the whole first-use flow. |
| 6 | U6: `benchmarks/`, removal presentation and cross-workspace suites | Wire benchmark providers, cleanup, report export and failure paths. Verify B6 service responses and release-package assets. Finish guide, screenshots and accessibility checks. |
| 7 | Independent reviewer, then lead | Check the installed UI with the [acceptance matrix](#acceptance-matrix). Resolve issues and rerun the integrated gate. No real workstation operations by default. |

The lead owns shared bindings, bootstrap, contract changes, generators, generated files and CI. Each workspace exports its own descriptors, not edits to a common list from three branches. Freeze the shared picker, review, notification and return contracts before wave 5. Use fixtures until a backend boundary is implemented; never ship a stub action. Integrate changes to shared code once before resuming the affected lanes.

## U1 — Navigation and presentation

### Five roots, one interaction model

| Workspace | Default list and selected detail | Primary next action | Empty or unavailable |
| --- | --- | --- | --- |
| **Profiles** | Name, readiness, model variant, exact runtime. Show the first blocker, effective settings and verification separately. | **Start…** if prepared; **Prepare…** for resolvable gaps; **Edit…** for a known incompatible choice. | **New profile…** can start before any assets exist. A failed read offers inspection, not creation of a second store. |
| **Models** | Registered models with variant count, local state, size and use. Expand into variants, files and optional roles. | **Add model…** or **Acquire…** for missing files. | Offer a local path or supported remote source. Display offline, gated and integrity blockers separately. |
| **Runtimes** | One row per family. Distinguish installed versions, profile usage and the operation target. | **Install…** or **Verify image…** for an explicit installation. | Show an empty installation set separately from unsupported builds or blocked inspection. |
| **Instances** | Profile at launch, state, endpoint, runtime and uptime. Show exact container identity in details. | **Logs** for a selected accessible service. | Say “No instances” only after a successful inspection. Offer foreground inspection even without rows. |
| **Jobs** | Operation, target, state, progress and time. Include active and recent terminal jobs. | **Open job**; show recovery only for eligible states. | Explain where jobs appear. Distinguish an empty filter, empty store and inaccessible store. |

Use one compact workspace strip, one focusable inventory, a selected summary or form and one active lower bar. Avoid permanent sidebars, full paths as row labels, decorative panels and duplicate status banners. Place filters and field-local selectors beside what they affect. Keep primary action locations predictable across loading, selection and completion.

```text
Profiles   Models   Runtimes   Instances   Jobs

  Profile        Model / variant      Runtime          State
> coding         local-code · Q4      Strata · vX      Preparation required
  writing        local-chat · Q8      Strata · vY      Prepared

  coding · 1 download, 1 conversion · GPU verification not selected
  Runtime version is fixed for this profile.

  Projector missing · 640 MiB download
  [Prepare…]  [Edit…]  [More…]                               ? Help
```

The sketch illustrates hierarchy, not literal sizes or an actual model. After an operation starts, show progress for the **same** target only. Offer **View job** on a durable receipt. Returning to a prepared profile presents **Start…**, never an automatic start or a redirected tab.

### Declarative navigation

Use [Textual screens](https://textual.textualize.io/guide/screens/) and `TabbedContent` for actual stack and workspace ownership. Use typed `ModalScreen` results for pickers and confirmations. Keep one typed declaration per action: stable ID, owner view/mode, required context, label, binding, placement, availability function, command or destination, return behavior and recovery path. The registry describes policy and documentation, not a second stack. Test descriptors without a terminal.

- Resolve keyboard, pointer, overflow, contextual help and palette commands from the same action. Use `check_action()` for enabled (`True`), hidden (`False`) or visible but disabled (`None`). Call `refresh_bindings()` on availability changes. Supply the reason for disabled actions. Recheck preconditions at dispatch and in the application command.
- `Tab`/`Shift+Tab` follow reading order; arrow keys select rows; Enter acts only on the focused control or documented row default. `Esc` returns safely from a child view; `?` opens contextual help; `r` refreshes current observations. Respect text input, selection widgets and focused editors. Keep quit distinct from Back and from cancel. Confirm unsaved changes; explain detached jobs before exit. Do not hide an operation that still requires foreground ownership.
- Record a temporary return context only for explicit handoffs: source view, resource and revision, draft, filter, stable row key, scroll, focus/action ID and destination. Ordinary tab switches restore each workspace's own selection. A removed item becomes unavailable with a safe fallback, never the next row under the old cursor. Closing or completing a job does not navigate.
- Generate `docs/ui/navigation.md` and `docs/ui/actions.md` from the declarations with `scripts/generate_ui_graph.py --check`. Sort stable IDs, escape labels and generate Mermaid plus a text table. Fail on missing or unreachable destinations, duplicate IDs or active shortcuts, invalid ownership, missing context, missing safe exits, handoffs without return policy or stale output. Check actual Pilot dispatch against the declarations. Review a rendered Mermaid diagram before release; text consistency alone does not prove rendering.

```mermaid
flowchart LR
    P[Profiles] --> E[Profile editor]
    E --> M[Model picker]
    E --> R[Runtime picker]
    M --> E
    R --> E
    P --> V[Review]
    Models --> V
    Runtimes --> V
    Instances --> L[Logs]
    L --> Instances
    Instances --> V
    V -->|Explicit View job| D[Job detail]
    Jobs --> D
    D -->|Back| Origin[Saved origin]
```

This diagram shows representative intents, not an automatic route after approval. Root tabs remain directly accessible when not covered. Require a user benefit for each cross-workspace jump:

| Explicit action | Context transferred and benefit | Safe return or invalidation |
| --- | --- | --- |
| Profile editor → choose/add model or runtime | Current draft and role constraints; select a variant or exact version without losing edits. | Return only the chosen identity. Cancel preserves original fields. Recompute compatibility after edits; never save implicitly. |
| Model/Runtime → New profile with selection | Preselect an exact identity to avoid re-entering it. | Return to that resource with the previous filter and selection. An unavailable choice remains unresolved. |
| Operation → View job | Store UUID and job ID from the durable receipt; inspect steps or recover without finding a row manually. | Back restores the initiating view and fresh outcome. If opened from Jobs, return to Jobs. A missing receipt cannot open the last job. |
| Profile → running instance | Verified launch receipt or an explicitly selected matching instance; open logs without a name search. | Restore profile context. If several match, require selection; if replaced, show unavailable. |
| Job → result or affected resource | Exact report, output or instance reference from that attempt. | Back restores job detail. Export or inspect only; do not reopen a stale approval. |
| Instance → Connect… | Live endpoint and exact served model ID. Preview examples or a Pi configuration change without retyping the URL. | Return to the same instance. Replacement, endpoint drift or a revised client file invalidates the preview. |
| Any view → Diagnostics | Scoped findings for the selected store or resource. Explain unavailable evidence and safe next actions. | Restore the draft and focus. Returning never applies a repair or restarts a service. |

### One lower bar and responsive layout

- Reserve **at most two terminal rows**: one concise status line and one action row. A blocking decision outranks progress, then the latest relevant outcome. The body contains full warnings, diagnostics and settings. Never let a long status wrap over actions.
- Order: **Back/Close**, primary, frequent secondary, **More…**, then applicable shell hints. Root views omit Back. Keep authentication contextual, refresh in Help, and destructive actions out of the primary position. In management mode show the selection count and a safe exit. A covered view has no active hints, shortcuts or pointer targets.
- Prototype the public `Footer` first. If ordering, overflow, pointer or focus tests fail, compose one `Static` status line, compact buttons and a single `OptionList` for overflow; never stack both. Use Rich `cell_len` and actual widget content regions including padding, scrollbars and wide characters. Drop optional hints before moving secondary actions into ordered overflow. Preserve safe exit, primary and overflow. Never truncate a destructive label. Block a confirmation that cannot fit safely.
- Use `DataTable` keyed rows and `update_cell` for changed facts; retain focus and scroll. Use `SelectionList` for explicit multi-select, `Collapsible` for advanced settings and `RichLog` for bounded logs. Hide technical columns before identity, state or the next blocker. Give progress flexible space, not a fixed narrow width. Provide full values in details. No horizontal scroll to find an essential action.
- Use semantic tokens for normal, muted, focused, successful, active, warning and failed states in dark and light themes. Pair color with words and a visible focus marker. Use Rich `Text` or escaped content for untrusted model names, errors and output; sanitize terminal control sequences. Check selection, disabled text and logs with color disabled.

| Terminal geometry | Behavior and checks |
| --- | --- |
| **120×30** | Primary design, documentation and full workflow reference. Show a useful summary without opening details. |
| 110×28 and 100×26 | Reduce optional columns and spacing; test all roots and representative reviews. |
| **80×24** | Minimum complete interaction. Scroll the body independently, collapse detail and preserve visible actions, safe exits and editable fields. |
| 160×45 | Expand progress, full version information and logs. Do not add commands purely because there is room. |
| Below 80 columns **or** 24 rows | One resize guard with current/minimum/recommended geometry when space permits. Block covered actions, including shortcuts and pointer hits. Preserve safe quit policy and drafts. Restore automatically, revalidate and never replay a key. |

Use `HORIZONTAL_BREAKPOINTS` and `VERTICAL_BREAKPOINTS` for TCSS changes. Measure each narrower pane independently; no terminal polling loop. Exercise 79×24, 80×23 and 60×20 as recovery cases, not fully supported layouts.

## U2 — Shared observations, review and Jobs

### U2a — Observation and access policy (A1, A7, A9)

Offer **Diagnostics** through Help and contextual blockers, not a sixth tab. Present Doctor findings with scope, severity, freshness, expected versus observed values and available remedies. A finding can open a new review; inspection itself does not repair anything. Keep offline mode visible and identify the exact steps that require upstream access. Local profiles and loopback services remain usable without a catalog refresh. Test a missing mount, denied GPU probe, replaced weight file and offline first launch.

Use [Textual workers](https://textual.textualize.io/guide/workers/) for blocking reads and timers only while an observation is relevant. Textual owns view lifetime, not durable execution. A cancelled worker thread may finish. Apply a result only if view generation, store, resource, endpoint, input revision and request generation still match. Coalesce duplicate refreshes, bound concurrency, update widgets on the UI thread and never cancel a command merely because a newer read started.

| Trigger | Read scope | Must not happen |
| --- | --- | --- |
| Enter or return | Visible local inventory, current selection and unresolved effects | Remote catalog update or a probe of every model |
| Visible active Jobs / job detail | Poll active steps and receipts; stop when hidden or terminal. Check for externally submitted jobs on re-entry and manual refresh. | Polling finished logs forever or changing tabs |
| Visible Instances | Bounded periodic inspection; faster targeted read after a lifecycle action | Treat denied or stale results as proof of absence |
| Save, build, acquire, convert, verify, remove | Invalidate affected references, profiles and active reviews. Reuse unrelated observations. | Reset a draft, explicit target, multi-selection or cursor |
| `r` or Retry inspection | Repeat the relevant noninteractive read | Prompt, submit work, update software, reconcile or resume |

Settings resolve through the backend once per scope. Separate application storage/access settings, saved profile values, one-operation overrides and adapter-native details. Show effective values and source; reset only the indicated scope. An edited root, device, endpoint or option invalidates the relevant review, not unrelated workspaces. Do not write a profile on navigation.

When a read reports `interactive-required`, expose **Authenticate and inspect** at view level, even with no rows or disabled approval. Use `App.suspend()` around the explicit foreground challenge when supported. Restore terminal and focus on success, failure or cancellation. Repeat only the blocked read if its context still matches. Never capture credentials or turn inspection into submission. For an already approved blocked job, **Reauthenticate and resume** is distinct and available only when the backend can safely continue unchanged work.

### U2a — Job progress and recovery

Show one row per operation, not per journal or phase. Enter, the primary button and **View job** open the same detail by store and job ID. Include the attempt, exact targets, start time, elapsed time, progress and result. Expand steps and logs without leaving the job. Show indeterminate progress when totals are unknown. Keep **Back** separate from **Cancel job…**; closing the viewer does not stop the worker.

| Observed status | Meaning and action |
| --- | --- |
| Queued, unclaimed | Offer **Resume queued job** only when the backend confirms R4 eligibility. Keep the original job and approval. If another client wins, display its progress. Never infer eligibility from elapsed time. |
| Running | Show current step or waiting reason; offer cancellation only if supported. A possibly active worker requires reconciliation, not resubmission. |
| Blocked | Show prerequisite or authentication action. Do not mistake it for a failed target. |
| Cancellation requested | Wait for confirmed stop. Never label the resource free prematurely. |
| Needs reconciliation | Explain uncertainty. Offer explicit **Reconcile…**; no retry or disposal while unresolved. |
| Failed / partially completed | Show successful, failed, skipped and unstarted targets separately. **Review failed…** selects confirmed failures only. Revalidate before retry. |
| Completed / Cancelled | Show exact outputs and remaining effects. Expose export and eligible management actions without implying artifacts will be removed. |

Keep **Verify** (functional evidence), **Benchmark** (performance) and **Monitor** (resource observations) separate. Keep readiness, verification and last job outcome independent. A failed benchmark does not make a prepared profile unlaunchable.

### U2b — Review once, approve exactly once (A2, A5, A6, A17)

Render common fields from typed adapter descriptors, using units, constraints, defaults and visibility rules. Keep native settings under Advanced and specialize only when a generic control would obscure behavior. Send the whole draft for domain validation. Preserve unsupported existing values with an explanation rather than silently substituting a default.

Show a concise change summary and an expandable resource list with source shards, tokenizer, template, conversion, optional assets and runtime. Explain which bytes are reusable, which are missing, which remain unverified and which operations require network, credentials or GPU access. Show effective mounts, output locations and API exposure on demand. Keep disabled features distinct from failed prerequisites. A retry must explain why a completed step will or will not run again.

1. Present intent, exact target, current and proposed settings, reused resources, downloads and sizes, conversions, build, GPU checks, temporary service lifecycle and warnings. Show a concise summary first and full details in the scrollable body. Keep **Back** and the named confirmation visible. Distinguish no work needed from unresolved inspection. Put destructive approvals on a dedicated confirmation with safe initial focus.
2. Any material edit invalidates the review. Disable approval until the current revision is ready. On a changed plan, show the difference and request a new decision. Allow **Build only** independently of model prerequisites only as a separately identified, reviewed intent before submission.
3. Submit the reviewed digest with a stable client submission ID. Disable repeated clicks and key repeats. Resolve a lost acknowledgment by that ID: confirmed with details → offer **View job**; confirmed with `history_cleared` → show the original ID and disposition without a dead link or resubmission action; proven absent → allow explicit resubmission of the same revalidated request; unknown → **Check submission** only. Never automatically submit, fall back to build-only or invent a second job.
4. Show actionable failures: what failed, affected resource, what did and did not run, whether work may still be active, and one safe next action. Keep long evidence in details. A failed inspection, unsupported model, denied access and uncertain external writer require different remedies.

## U3 — First real interaction

Implement **Instances → Logs → Back** first. Bind selected rows, pending actions and log readers to endpoint, daemon ID and full container ID from the application. A displayed name or abbreviated ID is never an action key. Show the service endpoint, profile at launch and relevant status. If a profile changed, label the running snapshot rather than substituting new settings.

Bound log history, allow pause/follow, keep the reader independent of the service and close the reader on return. Confirm **Stop…** against the bound instance. Test disappearance, replacement with the same name, endpoint change, inaccessible Docker and stale callbacks while the log view is open. Restore the original selection or a clearly identified safe fallback. This gate must pass via keyboard and pointer at both principal sizes before expanding the number of screens.

### Startup and connection (A10, A11)

Display only observed stages: creating, starting, loading, API available and ready. Prefer elapsed time to fictitious percentages. Keep Logs available during initialization. A timeout with uncertain creation calls for inspection, not another Start. Disable connection changes if the endpoint is unavailable or serves a different model.

**Connect…** shows the loopback URL, API model ID, context, output limit and feature evidence. Offer copyable values and redacted curl/Python examples, with selectable text when clipboard access is unavailable. **Configure Pi…** previews a separate, explicit change. Show conflicts and offer discovery instructions when the user manages Pi externally. No automatic client writes on launch. Test two same-profile instances, no Pi installed, a changed client file during review and a replaced service on the same port.

**Managed endpoint lifetime (R2).** Stopping a service does not release its client binding. Keep **Manage endpoints…** reachable from Instances even without a running row or the original profile. Show reserved ports, consumers and the reviewed service identity. Require explicit **Release endpoint…** or **Rebind…** with a client change preview. A stale or interrupted edit blocks reassignment until reconciled. Explain why active verification or benchmarking prevents stop or rebind. Test replacement using the same port and served ID but different settings.

## U5 — Parallel workspace implementation

### U5a — Profiles

**First use (A16).** On a confirmed empty store, show a compact hardware and storage summary, relevant access blockers and **New profile…**. Offer **Add existing model…**, **Install runtime…** and **Import profile…** through secondary actions or overflow. Keep a clear return to Profiles. No mandatory wizard, broad filesystem scan, automatic download or authentication. A failed inventory read must not trigger first-use initialization.

**Editing (A3, A5, A12–A14).** Show estimated GPU and host memory, peak disk and safety margin with confidence and assumptions. Recalculate when the variant, context, concurrency, placement, cache, draft or vision changes. Ignore stale estimates. Explain why a recommendation fits or why no recommendation is possible. Applying a preset requires an explicit choice and preserves visibility of user overrides. Preview which changes need preparation, relaunch or new verification. Keep **Save** separate from **Prepare…**. Offer a redacted launch preview in Details; it cannot authorize Start.

Export only the portable profile document. Import opens an editable draft with unresolved roles, compatibility issues and local matches. Ask before overwriting an export file. Test import on an empty offline store, cancel before save, conflicting names, a changed context estimate and an earlier job finishing during a newer edit.

- New profile → select primary model variant and compatible runtime → configure optional asset roles and launch settings → save. Allow either selection order. Use the shared pickers and show why a choice is incompatible or unknown. Preserve drafts when registering a missing resource. Resolve a proposed stable version to an exact selection before saving.
- Present common settings first: name, model, runtime version, endpoint, context and device. Gate draft, vision and native settings by capabilities. Show which changes are saved and which are one-launch overrides. Handle stale revision on save without overwriting another editor.
- **Prepare…** reviews missing prerequisites; **Start…** runs a fresh preflight against the same settings. Do not start on preparation success. Show the exact launch receipt and offer **View instance**. Keep **Verify…** and **Benchmark…** explicit. Duplicate a profile without duplicating weights. Removing a profile does not remove shared content.
- Test first use without a recipe, registration during editing, conflicting edits, unsupported options, a changed root, no-op preparation, interrupted preparation and a running instance with older settings.

### U5b — Models

**Discover existing models (A8, A14).** Let users inspect a chosen root or supported cache, review variants, duplicate content and ownership, then register only selected entries. Cursor movement does not change checkboxes. Explain **Reference external files** versus **Copy into managed storage…** and the space cost. A remote variant may have an unknown fit before metadata is available. Show ranked recommendations without hiding other choices or replacing an explicit variant.

- Separate model identity, variant, local files, derived artifacts and consuming profiles. Show source revision, format, quantization, completeness and size. Group shards under the variant; avoid a row per file in the top-level list.
- Offer **Add local…** and supported remote discovery. Make external read-only ownership explicit. Distinguish selecting metadata from downloading files. Show exact selected files and disk needs before acquisition. Do not require a profile to register or download a model. Do not require remote access to use a local model.
- Offer **New profile…** with an exact variant. Keep selecting an optional role distinct from changing the primary model. Explain corrupt or unverified artifacts and provide a reviewed repair path. Separate forgetting a reference from deleting owned files.
- Test local-only operation, gated or offline sources, missing shards, incompatible tensor layout, duplicate content, changed digest, ambiguous variant and a shared artifact protected from cleanup.

### U5c — Runtimes

**Install and compare (A4, A15).** **Install…** offers Automatic, Prebuilt or Build locally. Display the actual selected source, digest, transfer or build cost and offline blockers before approval. **Build…** selects the local strategy directly. A failed pull can offer a new build review, never automatic fallback. The version comparison lists profiles affected **if switched**, including reuse, conversion, relaunch and verification impact. Show “Cannot compare” for missing evidence. Installation does not change profile selections.

- Keep family rows. **Versions…** reveals exact installed releases, compatible stable suggestions, explicit targets, bundle identity and profile usage. Preserve an explicit target across refresh. Mark a disappearing version unavailable; do not silently switch to latest. There is no historical default.
- **Build…** works without a model or test. **Build and verify…** selects compatible profile snapshots for sequential verification on one resulting image. **Verify image…** targets an existing immutable installation. Show downloads, conversions and GPU costs together. Verification does not change a profile's pin.
- Keep Radiance's actual limitations visible. Do not expose a latest resolver or unsupported feature because another family supports one. Show additional verification as a new scoped job. Retry failed targets through Jobs, not a new selection inferred from current rows.
- Test build-only with zero models, unavailable source, version retained across refresh, change during review, multiple targets, missing evidence, an already installed image and a family change during progress.

## U6 — Benchmarking, cleanup and final integration

**Benchmark entry:** Profiles or Instances → Benchmark… → choose an eligible target and preset → review → View job → Results. Read options from the provider descriptor. Default to BetterBench without hardcoding its flags in a widget. If absent, explain the optional tool installation and show its separate review. Never install on tab entry or silently start a server. Show borrowed versus temporary instance, effective model, load, duration estimate if available, and cleanup responsibility. Confirmation must include any temporary GPU service.

**Results:** display provider, version, preset, completed phases, sample quality, units and warnings. Distinguish incomplete samples, unavailable metrics, estimates and unrecognized reports from zero. Offer native report export without automatically opening HTML. A second fake provider with different metrics and no HTML must work without editing workspace controls. Cancelling a benchmark leaves a pre-existing service running.

**Management:** keep multi-select and destructive actions out of ordinary browsing. Distinguish clearing completed job records, removing managed storage and forgetting a resource. Show item count, reclaimable bytes, affected references, protected resources and exact blockers. Confirm only the current approved subset. Changed references require a new preview. Exercise interrupted deletion recovery without broadening scope. Do not expose actions before B6 can enforce them.

**Recovery checks.** Exercise the [backend recovery contracts](launcher-backend.md#required-recovery-contracts) through Pilot. Block writes and cleanup on an authority conflict (R1). Race **Resume queued job** against a CLI recovery after admission but before worker claim (R4). Clear a completed job after losing its acknowledgment and check that the same submission still reports prior admission (R5). The UI must not offer to execute it again.

## Acceptance matrix

| Coverage | Required assertions |
| --- | --- |
| Navigation and layout properties | Generated registry is complete. Every applicable action appears once in the bar or overflow, in order. Measure cells with mixed-width names, combining marks, long targets, narrow dialogs and large progress counts. Never hide a safe exit. |
| Pilot interaction | At 120×30 and 80×24, exercise keyboard and mouse on every primary path, overflow, Back, Help, field typing, scroll and confirmation. Check actual visible labels, focus, clipped regions and hit targets, not just widget existence. Confirm covered shortcuts are inert. |
| Intermediate and expanded sizes | At 110×28, 100×26 and 160×45, exercise all lists, representative reviews, long job progress, error text, dark/light themes and no-color indicators. Verify useful extra width, not extra chrome. |
| Resize and asynchronous changes | Repeatedly cross width and height thresholds while editing, approving, authenticating, running and recovering. Deliver stale results out of order. Assert no lost drafts, duplicate overlay, changed target, automatic action or stuck focus. |
| Installed end-to-end CPU paths | Register a local model outside the catalog → save profile → prepare → inspect job → start → logs → return → stop. Build an engine with zero models. Verify two profiles on one image. Submit then lose the acknowledgment. Reopen and recover a job. Benchmark a borrowed instance. Refuse unsafe removal. |
| Planning and handoffs | First-run local registration, portable import without execution, unknown memory fit, changed settings, failed image pull, stale Pi preview and mixed preparation states. Assert the visible decisions match the backend contract and the exact reviewed target. |
| Generated evidence | Headless SVGs for an empty first launch, populated dashboard, preparation review, running job, blocked read, logs, benchmark result and removal confirmation. Check generated navigation, actions and representative screenshots in `bash scripts/check.sh`. Review actual rendering and terminal contrast separately. |

Use [Pilot](https://textual.textualize.io/guide/testing/) for actual focus and events; reuse applicable scenarios from the reference `tests/test_*_tui.py` and `tests/test_tui.py`. Adapt the deterministic SVG generator, not its recipe fixtures. Use Hypothesis on pure production policies with `derandomize=True`, `database=None`, up to 50 examples per property and 20 sequences of 15 steps initially. Record minimized regressions as explicit tests. Measure suite time before expanding. Use controlled clocks and bounded waits for observable state, not sleeps or randomized full TUI runs.

**Traceability to the 17 interaction requirements:** U1 covers declarative navigation (3), lower bar (4), consistent layout (5), column priorities (6), progressive disclosure (7), reduced chrome (14), semantic color (16) and geometry (17). U2 covers on-demand authentication (1), automatic refresh (2), review (8), vocabulary (9), scoped settings (11), targeted invalidation (12) and recovery (13). U5c covers runtime operations (10). All lanes own usability regressions (15); U6 enforces the integrated matrix.
