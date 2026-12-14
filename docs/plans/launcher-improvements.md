# Launcher improvements: implementation plan

Make the launcher predictable for everyday use without weakening approval, recovery or artifact ownership. Optimize for a **120×30** workstation. Keep **80×24** fully usable. Keep exactly four workspaces: **Recipes**, **Instances**, **Runtimes** and **Jobs**.

## How to use this plan

Proposal numbers identify requirements, not delivery order. The [delivery plan](#delivery-plan) assigns packages, dependencies, files and integration gates. Start from the last integrated checkpoint, not from an unmerged sibling's changes. Use **at most three concurrent streams in total**, and fewer when files, behavior or resources overlap.

| Concern | Requirements | User-visible result |
|---|---|---|
| Access and observation | 1, 2, 12 | No startup prompt, manual refresh ritual or unrelated full reload. |
| Navigation and actions | 3, 4 | A single route and decision for each intent, with one predictable lower bar. |
| Workspace presentation | 5, 6, 7, 14, 16, 17 | Readable inventories, selected-resource summaries and restrained color at desktop and compact sizes. |
| Operations | 8, 9, 10, 11, 13 | A clear review, explicit effects, useful defaults and a safe next step on failure. |
| Verification | 15 and [release checks](#release-checks) | Measured workflows, validated routing, actual rendered controls and reproducible documentation. |

### Technology decisions

**Use Textual for interaction, Rich for terminal text, Mermaid for diagrams and Hypothesis for generated tests.** The launcher supplies the decisions these tools cannot make: action ownership, safe scope, display priorities and approval rules. Keep the application registry small. Do not build a second UI framework around it.

| Reuse | What it supplies | What remains application-specific |
|---|---|---|
| [Textual](https://textual.textualize.io/) 8.2.8 | Actions, bindings, screen lifecycle, widgets, TCSS, themes, workers and Pilot | Which actions are available, where they lead, what a view observes and which operation it may submit |
| [Rich](https://rich.readthedocs.io/en/stable/text.html) | Literal styled text, terminal cell measurement, bounded overflow | Which values to show, abbreviate or move into details |
| Python standard library | Typed records, enums, graph traversal and narrow AST checks | Route validation, declared handoffs and coverage rules |
| [Mermaid flowcharts](https://mermaid.js.org/syntax/flowchart.html) | Diagrams rendered in Markdown by GitHub | Deterministic projections of the registry, not a second navigation definition |
| [Hypothesis](https://hypothesis.readthedocs.io/en/latest/) | Generated examples, sequences and shrinking under pytest | Domain invariants and minimal reproductions of discovered failures |

Keep the installed launcher dependency set unchanged. Textual already requires Rich; [development requirements](../../dev-requirements.txt) pin Rich 15.0.0 for reproducible rendering. Use public APIs compatible with the installed launcher, not features that work only under a development pin. **Hypothesis is the only approved new direct dependency, for development and CI only.** No router, graph package, application state-machine engine, snapshot plugin, JavaScript toolchain or external diagram service.

Before creating a helper, check the pinned framework API and show the missing behavior in a focused test. Prefer composing native widgets and small pure decisions over wrappers that simply rename framework calls. Keep Textual and Rich objects out of job journals and domain approval evidence.

### Non-negotiable boundaries

- Follow [project instructions](../project-instructions.md), [launcher contracts](../launcher.md) and the [runtime preparation and Jobs design](runtime-preparation-and-jobs.md). Use this plan for the target TUI, not the three-workspace layouts in earlier design documents.
- Preserve CLI commands, noninteractive operation, installed snapshots, existing job formats, historical evidence and local recipe selections. No new runtime dependency, database, daemon, global state machine or fifth workspace. Do not change model, runtime or recipe pins to simplify a screen.
- Keep catalog availability, My recipes membership, operation selection and deletion eligibility independent. An empty library stays empty. No routine inspection, download or testing of nonmembers or archived recipes. Explicit one-off targets do not change membership.
- Navigation, refresh, defaults and successful authentication never grant authority. Revalidate the reviewed scope and identities under the existing command guards. Never silently retarget an operation, retry uncertain work, publish a candidate, adopt a result or start a service.
- Use CPU-only fixtures with isolated roots and simulated external services. No workstation Docker operations, real privilege prompts, GPU work, downloads or modifications to user resources during implementation. Workstation validation is a separate operator decision.

## 1. Authenticate only when needed

Users can open the dashboard and browse recipes, runtimes and saved jobs without a sudo prompt. An operation that requires elevated Docker access handles authentication in context.

- Remove the startup sudo prompt and permanent **Authenticate** buttons from preparation, candidate testing, trial verification and cleanup screens.
- Use direct access when available and permitted. Otherwise, use cached sudo authorization where supported. Keep passive refreshes noninteractive. If access is unavailable, show which checks could not run rather than reporting an image as missing.
- When a read-only observation or preview returns `interactive-required`, offer **Authenticate and inspect** in the affected view. This action belongs to the view, not a selected row or an enabled approval. It must be reachable even when Instances has no rows or **Prepare** is disabled. Register it as a contextual foreground action, not a permanent button or a navigation destination.
- On explicit activation of **Authenticate and inspect**, authenticate once. If the view, resource scope, endpoint and input revision still match, repeat only the blocked observation or preview. Restore the draft and focus. Do not start, resume or approve work. Require an explicit decision on the resulting plan. If scope changed, discard the pending request. Cancellation, refusal or a failed recheck must not cause a prompt loop.
- If a foreground action needs fresh sudo credentials, suspend the TUI, let `sudo` prompt in the terminal, then restore the screen, selections and focus. Continue the requested action only after revalidating its scope and preconditions. Cancellation or refusal leaves the user on the same screen without starting work.
- Authentication does not grant direct socket access, switch Docker endpoints or authorize an operation. Preserve existing approval and daemon identity checks. If the reviewed plan changes, show the changes and require fresh approval.
- Background workers never prompt. If authorization expires, show **Reauthenticate and resume** in **Jobs** only when the operation can safely resume. Reconcile uncertain execution before retrying; never repeat a completed step just to refresh credentials.
- Keep `llm-recipes authenticate` for CLI compatibility. Interactive commands should not require a separate authentication command. Noninteractive commands must fail with actionable guidance instead of waiting for input.

Use Textual's `App.suspend()` around the foreground credential interaction where supported. Restore the active screen on success, refusal or exception. If the terminal cannot be safely suspended, give actionable guidance rather than prompting behind the UI. Do not run the credential prompt in a worker or collect passwords in a Textual field.

**Acceptance checks:** At 120×30 and 80×24, simulate direct access, cached access and expired credentials. Start with zero selectable instances and separately with a blocked preparation preview. Verify no startup prompt, one explicit challenge, a fresh observation and no execution until approval. Exercise cancellation, refusal, a changed draft, repeated passive refreshes, unrelated Docker errors and safe job recovery. Preserve focus and selection.

## 2. Keep TUI information current automatically

Remove permanent **Refresh**, **Reload**, **Refresh catalog**, **Refresh check** and **Recheck** buttons. Keep **`r`** as a manual refresh shortcut for the current view after external changes. Do not intercept typing in editable fields.

| View | When to refresh |
|---|---|
| Jobs and job details | On opening, when a job is recorded or changes state, and periodically while visible work is active. Stop polling hidden views and completed jobs. |
| Recipe catalog and runtime inventory | On opening and after relevant changes. Read local metadata without contacting upstream or inspecting unrelated recipes. |
| Runtime preparation and trial reviews | When inputs change, after successful authentication and when returning from an operation that could have invalidated the preview. |
| Candidate build and test reviews | Recalculate prerequisites when the selected recipes or data root change, after successful authentication and when returning from an operation that could have changed the required inputs. |

Preserve selections, explicit build targets, cursor, scroll position and focus. Ignore stale results. Offer **Retry inspection** for ordinary read failures and the item 1 foreground action only for `interactive-required`. Neither polling nor `r` prompts. Show missing inputs and other known blockers in the review instead of treating them as inspection failures.

Refresh is read-only and noninteractive. Keep **Inspect image**, **Check runtime**, **Retry build**, **Review failed** and **Reconcile** as explicit actions. Refresh must never prompt, build, download, convert, run tests or resume work.

Disable test approval until the current prerequisite review is ready. Keep **Build only** independent of recipe prerequisites. Revalidate before execution. If the required work changes, show the revised plan and require fresh approval.

**Acceptance checks:** Verify live job progress, polling limits, refresh after an external file change, typing `r` in the data-root field, failed inspection and retry, stale results and changed prerequisites at execution. Check selection, scroll and focus at 120×30 and 80×24. Confirm that **Review failed** still targets only confirmed test failures.

## 3. Make navigation deterministic with a declarative registry

Use a typed Python registry as the single source of truth for permitted navigation and action ownership. Generate diagrams and action tables from the same declarations that drive the TUI. A user should be able to predict where to start an operation, what a control will do and where **Back** will return.

Keep the four dashboard tabs. Prefer a hierarchy within each workspace. Treat cross-workspace handoffs as exceptions that must preserve something valuable to the user. Do not add a new navigation framework, runtime dependency, database or global workflow state machine.

### What the graph represents

- A **workspace** is a dashboard tab. A **view** is a user-visible destination with a clear purpose, not necessarily a Python class, modal or new screen. A job's Overview, Build, Tests and Logs can be sections of one destination.
- An **action** is a user intent, independent of its label and input method. A button, menu item and shortcut for the same intent share an ID, availability rule and handler. A control whose purpose changes must expose the correct action ID and label together.
- A **route** maps a source view and action to a destination, required context and return policy. An action that stays in the view, such as following logs, needs no navigation edge. A command such as **Cancel job** is not a destination.
- A **state** changes available actions or content. Loading, ready, running, failed and blocked are not separate destinations by default. Use the domain's existing job, verification and recovery states. Do not duplicate the journal in the UI.
- A **handoff** is a route that crosses ownership boundaries with a specific resource or approved operation. Ordinary tab selection, Help, Back and a user-requested switch to the Jobs list are shell navigation, not permission to call arbitrary actions in another workspace.

### Workspace ownership and canonical destinations

| Owner | Canonical entry points and responsibilities | Boundary |
|---|---|---|
| Recipes | My recipes, catalog membership, readiness, recipe preparation, launch configuration and recipe data management | Removing membership is not data deletion. Keep data management available for a nonmember without enrolling it. |
| Instances | Running instance selection, service endpoint, logs and stop | Operate on the selected instance, not whichever recipe is highlighted elsewhere. |
| Runtimes | Family inventory, versions and target selection, pinned preparation, device checks, candidate images, build and test reviews, adoption and rollback where supported | Selecting a target never changes recipe pins. Preserve build-only, combined build and test, and later tests on the exact image. |
| Jobs | Recorded operations, job details, progress, logs, cancellation, reconciliation, retry or continuation of saved work, archive and cleanup | Do not offer a second general-purpose recipe or runtime configurator. Delegate a fresh review to its owner with the saved scope. |

The workspace owns the user-facing decision, not the underlying service. Reusing a planner, verifier, widget or review renderer does not justify another navigation route. Keep CLI contracts, historical records, backend guards and approval semantics independent of the registry.

### Registry and dispatch contract

Use stable identifiers, typed records and ordinary Python functions. Keep declarations importable without starting Textual, reading a checkout, inspecting Docker, contacting upstream or loading user preferences. Suggested module boundaries:

| Location | Responsibility |
|---|---|
| `scripts/ui_navigation.py` | Workspace and view IDs, route declarations, typed context requirements, handoff reasons, return policies and pure route resolution. |
| `scripts/ui_actions.py` | Action IDs, owner, label, shortcut, presentation category, availability and handler identity. Keep this with navigation if a separate module adds no clarity. |
| [Dashboard](../../scripts/tui.py) and a small Textual adapter | Resolve requests, change tabs, open and dismiss views, restore focus and deliver typed results. Keep screen factories out of the pure registry. |
| Workspace modules | Render the current state, supply scoped observations and emit action requests. Keep local layout, scrolling and field editing local. |
| `scripts/generate_ui_graph.py` | Validate declarations and generate stable Markdown and Mermaid output without requiring an installation. |

Each declaration must answer the following questions:

| Record | Required information |
|---|---|
| View | Stable ID, owner, title, canonical parent or workspace root, applicable modes. |
| Action | Stable ID, one owner, label, navigation or local operation, applicable views, availability rule, presentation category, shortcut if any. |
| Route | Source, action, destination, required context type, return policy and any explicit handoff justification. |
| Runtime request | Action ID, active source view, typed resource identity and the relevant selection or review revision. Never derive identity from a label, row number or truncated image ID. |
| Return context | Origin workspace and view, stable selected resource key, focus target, scroll position and any unsubmitted input that must survive the handoff. Keep this transient, not in job journals. |

Example contracts, using illustrative IDs rather than prescribed class names:

| Source + action | Required context | Destination | Return |
|---|---|---|---|
| `runtime_families` + `review_build` | Build scope, family, selected baseline | `build_review` | Same family, explicit target and focus |
| `candidate_images` + `test_image` | Scoped build key, attempt and immutable image ID | `candidate_test_review` | Same image in the picker |
| `preparation_progress` + `view_job` | Exact recorded preparation key | `job_details` | Originating workspace and recipe; do not reopen a completed approval |
| `jobs` + `open_job` | Scoped job key | `job_details` | Same Jobs row, filters and checked targets |
| `job_details` + `review_preparation_retry` | Failed job key and saved recipe, options and data root | `preparation_review` | Same job details without starting work on Back |

**Resolution rules:**

1. Resolve the active view, action and resource from a single observation. For a given source, action and valid context, permit exactly one destination or local handler. Reject missing or ambiguous matches; never depend on registration order or an invisible previous caller.
2. Use the same availability decision for buttons, menus, shortcuts, Help and dispatch. Distinguish hidden, disabled with a reason, and enabled. A shortcut must not bypass a disabled control or activate a covered view. Respect text entry and modal focus.
3. Validate the request again at dispatch. If the resource disappeared or its identity changed, stay in the current view, explain why and refresh. Never substitute the next row, another checkout, a newer build attempt or another image.
4. Route navigation through the adapter. Views may return typed results; they must not directly switch another workspace's tab, reach into its widgets or chain arbitrary screen-opening callbacks. Local presentation changes do not require a trip through the router.
5. Keep navigation separate from command authorization. Opening a destination, restoring state or following a link never approves, retries, adopts, deletes or launches anything. Commands still validate their preconditions under the existing guards. Ignore late results for a replaced view, selection or review revision.

### Cross-link policy

For every handoff, record the source, destination, user benefit, exact context transferred, unavailable behavior and return destination. A shared implementation, related feature or spare space for a button is not a reason. If normal navigation preserves the same context at little cost, prefer normal navigation.

| Permitted handoff | Justification and limits |
|---|---|
| Recipes or Runtimes → Jobs | **View job** opens the exact operation just created or identified. Do not search by display name. Until a durable job ID exists, offer **Hide progress** only when safe. |
| Recipes → Instances | A successful foreground start carries the verified endpoint, daemon ID and full container ID from creation. Select only that identity. If it has not appeared, report the pending observation. If the user has moved on, report completion without moving focus. Never fall back to a matching name. |
| Jobs → Recipes or Runtimes | A scoped retry, continuation or recovery needs saved inputs that the user should not have to reconstruct. Open only the applicable review, not a generic setup screen. Preserve the failed job or batch identity. |
| Jobs → Runtimes for a verified result | An explicit adoption review can carry the exact recipe, image, verification evidence and data root. Recheck eligibility. Never adopt automatically or use a pass for another recipe. |

Other handoffs require a documented reason and a test before admission. Model a return as unwinding the existing navigation context, not as a second forward link. Prevent loops such as Jobs → retry review → the same Jobs details → retry review. Reuse the existing destination when appropriate.

### Return, focus and background behavior

- **Back** or **Esc** leaves a review without executing it. Details opened from an inventory return to it. A temporary handoff returns to its recorded origin; explicit tab navigation must not reuse an unrelated stale return target. Preserve the Jobs shortcut and its return behavior.
- Restore focus by stable control ID and selection by resource identity. If a target is gone, focus the owning inventory and explain the change. Do not fire a primary action during restoration.
- **Hide progress** leaves owned work running. **Cancel job** requests cancellation explicitly. **Close** never implies cancellation. Preserve safety restrictions on leaving a non-detachable operation or quitting with active workers.
- Background completion and refresh may update status and availability, not switch tabs, open dialogs, steal focus or replace an explicit target. If a focused action becomes unavailable, choose a safe fallback, never a destructive action.
- Apply items 1 and 2 through the same interaction rules. Credential renewal and ordinary refresh are not navigation destinations. An inspection retry must remain distinct from a job retry.

### Simplification audit for implementers

Inventory every visible action, menu item, shortcut, screen push, dismissal result and tab change. Record its owner, destination or local effect, availability, alternate entry points and proposed disposition: keep, merge, move, hide until applicable or remove. Prove that every supported workflow remains reachable before removing an entry point.

| Inspect | Required outcome |
|---|---|
| [Dashboard](../../scripts/tui.py): `_update_recipe_actions`, `_open_recipe_menu`, `check_action`, Jobs focus and return handling | Do not repeat the current primary action in **More**. Keep equivalent shortcuts. Give direct tab selection and temporary handoffs explicit return semantics. |
| [Recipe library](../../scripts/recipe_library_tui.py) and [removal](../../scripts/removal_tui.py) | Use one scoped recipe data management workflow for members and nonmembers. Separate unlisting, artifact cleanup and complete data removal. |
| [Runtime build](../../scripts/runtime_build_tui.py) and [versions](../../scripts/runtime_inventory_tui.py) | Remove duplicate preparation and device-check entry points where selecting the target suffices. Preserve exact historical pins, pinned-only families and immutable candidate checks. |
| [Candidate images](../../scripts/candidate_images_tui.py), [candidate tests](../../scripts/candidate_tests_tui.py) and [earlier trials](../../scripts/runtime_trial_tui.py) | Distinguish a new review, a saved batch and historical recovery explicitly. Share rendering, not implicit caller-dependent behavior. Avoid arbitrary preparation or catalog detours. Keep recovery reachable whenever evidence requires it. |
| [Jobs](../../scripts/jobs_tui.py): `_primary_key`, `_open`, `_open_candidate`, archive and cleanup selection | **Open job** always opens one details destination. A combined build-and-test row retains both backend keys and exposes both sections. Do not let previous navigation change what Enter means. |
| [Preparation](../../scripts/preparation_tui.py), [pinned jobs](../../scripts/pinned_runtime_tui.py) and [build details](../../scripts/runtime_build_tui.py) | Replace redundant history pickers with scoped details. Reuse `JobKey` and `JobsScope`; include kind, prefix, checkout where applicable and identifier. Preserve attempt, generation and image identity for operations that require them. |

Use one prominent next action where possible. Keep frequent secondary actions visible, move infrequent controls into a contextual menu or management mode, and expose recovery only when applicable. Avoid permanent placeholders for actions that cannot apply to the selected resource.

**Workspace defaults:** Jobs shows **Open job** and **Manage…**, with selection controls only in management mode. Archive and cleanup share a visible selection, but evaluate eligibility independently and retain separate approvals. Runtimes offers **Build…**, **Test image…**, **Versions…** and **More…** when applicable. Keep recovery reachable and preserve the direct build-only and combined build-and-test flows.

### Native action and screen integration

- Use [Textual actions and bindings](https://textual.textualize.io/guide/actions/) for keyboard dispatch. Adapt the registry's availability result to `check_action`: `True` means enabled, `False` means hidden and `None` means visible but disabled. Preserve the reason for the bar and Help. Leave unrelated framework actions and field editing to Textual.
- Call `refresh_bindings()` when the active selection, mode, scope or observation changes action availability. Render buttons and menu entries from that same decision. Never assume a binding check has authorized a button click or a delayed command.
- Keep `TabbedContent` for the four roots. The adapter uses the [native screen stack](https://textual.textualize.io/guide/screens/), typed `ModalScreen` results, `push_screen` and `dismiss` for subordinate views. Let Textual own mounting, stack order and ordinary focus restoration. Retain only the resource keys, draft and origin information needed beyond native behavior. Do not mirror the stack in a second router.
- Test a state change while Help or a menu is open, an editable field containing a shortcut, and a covered screen. One user event must reach one eligible action. No private Textual dispatch hooks.

### Generated documentation and enforcement

- Generate `docs/ui/navigation.md` with a workspace overview, a diagram per workspace and a handoff-only diagram. Generate `docs/ui/actions.md` with action IDs, owners, labels, shortcuts, availability, context, destinations, return policies and handoff reasons. Use stable sorting, escaped labels and no machine-specific values. Generate Help from the same shortcut definitions.
- Emit fenced `mermaid` blocks using a conservative `flowchart` syntax. Derive stable, unique, prefixed node IDs from view IDs, not labels. Quote labels and escape reserved characters using Mermaid entities. Test duplicate titles, quotes, punctuation, Unicode and the reserved word `end`. Include only declared labels, never runtime paths, job IDs or user input.
- Generate the overview, workspace views, cross-links and accessible Markdown tables from the same validated records. Compare node and edge sets with each intended projection; test deterministic output under shuffled declaration order. A byte-for-byte `--check` detects drift, not rendering errors. Inspect the diagrams in a [GitHub-compatible preview](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/creating-diagrams) before release. The generator and its checks must run offline.
- Add `python3 scripts/generate_ui_graph.py --check` to [the CPU check script](../../scripts/check.sh), following the [screenshot generator](../../scripts/generate_tui_screenshots.py) pattern. Fail on missing or stale output and print the regeneration command. Do not maintain a second handwritten graph.
- Validate unique IDs, one owner per action, known references, unambiguous routes, reachable destinations, valid exits, compatible context, shortcut conflicts in overlapping scopes and justified cross-links. Check forward routes separately from Back edges and intentional retry loops.
- Detect navigation outside the adapter with a narrow Python AST check for screen pushes, switches and dashboard tab writes in production TUI modules. Exclude tests and screenshot fixtures. Supplement it with observed transitions in Pilot tests; static inspection alone cannot establish callback behavior.
- Track visible actions by view and state, handoff count, navigation depth, interactions for common tasks and tested route coverage. Report changes for review rather than imposing arbitrary limits. Include a representative enabled scenario for each conditional route and a rejected scenario for each guard.

### Acceptance checks

Use CPU fixtures and Textual Pilot at **120×30** and **80×24**. Start each behavior change with a failing regression test. Assert visible outcomes and actual selected identities, not just registry contents or private callback order.

- Test the validator against invalid registries: conflicting destinations for the same source and action, unreachable views, missing return policies, shortcut collisions and unjustified handoffs. Verify generation is deterministic and `--check` detects drift.
- Exercise buttons, keyboard shortcuts, Enter and menu alternatives. Verify the same scoped intent and destination. Test editing, covered screens, disabled controls and repeated activation. A single user action must not open two reviews or issue duplicate commands.
- Exercise Recipes → prepare → exact job → Back, foreground launch → exact instance → logs, Runtimes → build only, combined build and test → job details → results, existing image → additional tests, failed-only retry and earlier trial recovery. Confirm that navigating alone produces no side effects.
- Open the same compound job from its workspace and from Jobs. Verify identical details, build and test evidence, and correct return to each origin. Include equal-looking IDs across kinds and checkouts, a changed attempt, a stale generation and a missing target.
- Refresh, resize, authenticate and complete background work while another view is active. Preserve typed values, focus, filters, checked jobs, scroll and explicit runtime targets. Verify that Back, Hide, Cancel and Quit remain distinct.
- Retain the protections in [dashboard tests](../../tests/test_tui.py), [Jobs tests](../../tests/test_jobs_tui.py), [runtime inventory tests](../../tests/test_runtime_inventory_tui.py), [build review tests](../../tests/test_runtime_build_tui.py) and [preparation retry tests](../../tests/test_preparation_tui.py). Update [the launcher guide](../launcher.md) and screenshots with visible changes. Run `bash scripts/check.sh`.

**Maintenance rule:** A change to user-visible navigation is incomplete without the corresponding registry declaration, generated documentation and behavior test. A new handoff also needs a reason, a negative test for stale or missing context and a verified return path.

## 4. Give every view a predictable lower navigation bar

The active view owns one lower bar. Users should find the next action, a safe way back and any important status in consistent positions. The bar presents actions from item 3; it does not define new routes, shortcuts or availability rules.

### Layout contract

Separate the selected resource, operation status and commands. Do not interleave them or stack a second application footer below a dialog.

| Area | Content | Placement |
|---|---|---|
| Selection and settings | Selected family, exact target, checkout, data root, filters, configuration and extended diagnostics | In the view body beside the relevant selection or form. Scroll the body independently. |
| Status | One concise message for this view: blocker, error, progress or outcome | One reserved line immediately above the action row. Do not insert buttons or expandable controls into it. |
| Actions | Safe return when applicable, primary action, frequent secondary actions, optional overflow, applicable shell hints | One compact row at the bottom of the active view, outside the scrolling body. |

Use at most two terminal lines for the bar, including status. Reserve its space during loading, refresh and progress changes so controls do not jump when a message appears. Do not reserve space for individual inapplicable actions. A dialog uses its own bottom edge; suppress the underlying dashboard's footer, hints and pointer targets while covered. The status line is not a substitute for an approval summary, safety warning or full error report.

**Placement and priority:**

- Keep the left-to-right order stable: **Back** or **Close** when applicable, primary action, secondary actions, **More…** when needed. Align applicable shell hints at the trailing edge. On workspace roots without a return action, start with the primary action. An explicit temporary handoff must expose its return action.
- Render an action once. A clickable shortcut hint and its label form one control, not an extra button and a repeated footer entry. Only advertise keys that work in the active view and focus context. Standardize **Esc** for safe return and **?** for contextual Help. Do not advertise **Quit** as the way to leave a dialog.
- Keep **Refresh** available through `r` and Help as specified in item 2, not as a permanent button or repeated hint. Do not add permanent authentication controls. Include framework-provided entries such as the command palette in the width and shortcut audit; do not let them displace application controls.
- Keep destructive or exceptional actions out of the default primary slot. In a dedicated confirmation view, name the exact operation, keep the safe exit visible and preserve explicit approval. Never turn **Back**, **Close** or **Hide progress** into **Cancel job** as state changes.
- Resolve status from the active resource and operation. Prioritize a blocking error or required decision over progress, then the latest relevant outcome. Keep unrelated background events in Jobs. Use a short job reference for orientation, with the complete ID in details. Dispatch using the full scoped key, never the displayed abbreviation.
- While a scoped operation runs, show **View job** only once a durable job key exists and the handoff is valid. Before that, show **Hide progress** only for detachable work. Never attach a previous build's action or progress to a different selected family. Keep unrelated enabled actions available without leaving rows of disabled buttons.

### Example layouts

These sketches illustrate grouping and priority within a compact pane (not a terminal size requirement). They do not prescribe new shortcuts or require every action to be a button. The selected target and build source belong in the runtime body, not below the action row.

```text
Runtimes · idle
Target: v0.46.0-rocm10.2.0-torch2.15.0      ← body
────────────────────────────────────────────────────────────
ComfyUI · Ready to review a build
[Build…] [Test image…] [Versions…] [More…]           ? Help

Runtimes · build in progress
────────────────────────────────────────────────────────────
ComfyUI · Building · Job 0184a8ac
[View job] [Test image…] [Versions…] [More…]        ? Help

Jobs · browsing
────────────────────────────────────────────────────────────
Strata · Testing recipe 1 of 2
[Open job] [Manage…]                                 ? Help

Jobs · managing a selection
────────────────────────────────────────────────────────────
2 finished jobs selected
[Back] [Archive…] [Clean up…] [More…]                ? Help

Build review · two recipes selected
────────────────────────────────────────────────────────────
2 GPU tests · 1 shared download · 640 MiB
[Back] [Build & test 2] [Build only]                 ? Help
```

Do not infer readiness or approval from the absence of an error. If status is unknown or no message is relevant, show the observation state or leave the line empty. Do not fill it with generic instructions.

### Compact behavior and interaction

- Measure available terminal cells inside the actual pane or dialog, accounting for padding, borders, scrollbars and wide characters. Fit using measured labels, not a fixed terminal-width breakpoint. Never wrap the action row or require horizontal scrolling to reach its controls.
- On overflow, shorten optional hints first, then move lower-priority secondary actions into **More…** in a stable order. Use concise, unambiguous action labels. Keep the safe exit, primary action and access to overflow visible. Closing **More…** restores focus to its trigger. Do not introduce a second nested overflow menu.
- At all supported sizes, primary and exit controls must be fully visible without scrolling the form. If an unusually narrow view cannot display a safe confirmation and its exit, block confirmation and explain how to resize. Do not truncate a destructive action into an ambiguous label.
- Keep Tab order consistent with visual order. Enter activates only the focused control or the documented row action. A refresh, resize, cursor change or background completion must not silently reassign the focused command. Restore focus by action ID or use a safe fallback if it disappears.
- Keep field-local controls beside their fields, such as choosing a data root or selecting recipes. Do not duplicate them in the bar. Keep multi-selection tools in an explicit management mode rather than ordinary browsing. A progress update changes the status line, not the layout of the entire view.

### Implementation boundaries and acceptance checks

- Prototype the native `Footer` with compact presentation and the palette hint disabled. Reuse it if it meets the ordering, disabled-state, return, overflow and focus tests. Otherwise compose the action row from compact `Button` widgets, an `OptionList` for **More…** and a `Static` status line. Use public binding APIs in either case. Never layer a custom row over an active footer or subclass private footer internals.
- Use one shared Textual presentation component with a small, testable layout function. Inputs are the active view and mode, resolved action descriptors from item 3, status and available width. Output is the ordered visible actions, overflow actions and shortcut hints. The renderer emits the original action IDs. It must not query Docker, read job records, decide approval eligibility or navigate independently.
- Audit the dashboard `#status` and `Footer` in [tui.py](../../scripts/tui.py), both runtime action rows, build status, job links and source controls in [runtime_build_tui.py](../../scripts/runtime_build_tui.py), and the two action rows and archive filter in [jobs_tui.py](../../scripts/jobs_tui.py). Include Recipes, Instances, catalog, job details, progress, recovery and all modal reviews. Remove superseded controls rather than placing a shared bar underneath them.
- Cover the running-build example with a full-length job ID, long target, expanded build source, a family switch and a narrow resize. Verify that the right job opens and that no stale handoff survives the selection change. Test idle, loading, blocked, running, failed, completed and management states where applicable.
- Add Textual Pilot regressions at **120×30** and **80×24**. In launch settings, **Start** and **Cancel** must be visible and **Reset defaults** reachable. In removal, the safe exit must fit beside the applicable actions. Check actual rendered labels and mouse hit targets against the visible dialog and viewport, not just widget existence or `is_on_screen`. Exercise keyboard navigation, overflow, dismissal, covered controls and resizing in both directions.
- Test that visible and overflow actions together contain exactly the applicable bar actions, without duplicates or conflicting shortcuts. Verify that long messages cannot hide controls, the action row stays anchored, and full diagnostics remain accessible. Update representative [dashboard screenshots](../../scripts/generate_tui_screenshots.py), the [launcher guide](../launcher.md) and the generated action inventory from item 3.

## 5. Standardize workspace layouts

Use the same reading order in every workspace: active tab → inventory → selected-resource summary → status → actions. Give the inventory the remaining height. Place advanced forms in the applicable review, not permanently below the table. Keep the status line for transient information, not a repetition of the selected row.

| Workspace | Selection summary | Normal interaction | Empty state |
|---|---|---|---|
| Recipes | Effective release, launch-relevant options and the first concrete blocker, if any | **Configure launch…** when ready, **Prepare…** when preparation can help, otherwise explain the blocker or offer inspection retry | Offer the catalog. Distinguish an unconfigured library, an intentionally empty library and unavailable members. |
| Instances | Recipe, service endpoint and current lifecycle detail | **Logs** and **Stop** target the exact observed container. Leaving logs never stops the service. | Say that no services are running only after a successful observation. Offer **Authenticate and inspect** if credentials block listing. |
| Runtimes | Family, effective usage, selected operation target and relevant local image evidence | Review a build, test an existing image or inspect versions. See item 10. | Distinguish no compatible images from unknown Docker access or unavailable source. |
| Jobs | Exact operation, current stage, result counts and next safe decision | Open canonical details or enter management mode. Keep the archived filter local to Jobs. | Distinguish no records, no filter matches, inaccessible history and incomplete observations. |

Key instance rows, launch handoffs and pending actions by the bound Docker endpoint, daemon ID and full container ID. Names are display values, not proof of identity. Revalidate the binding and the managed container before opening logs or stopping it, including after authentication. Address the command by full ID on that binding. A missing, replaced or unverifiable container invalidates the action. Refresh without silently transferring the selection or command to a replacement.

Keep a small, useful summary at 80×24 and add information when space permits. Do not add an always-visible sidebar. If a resource is unavailable, keep its reason visible rather than silently removing the user's selection. Never leave a previous resource's controls active on an empty list.

**Acceptance:** Exercise zero, one and many rows, loading, a failed observation, an unavailable member and an externally removed resource in each relevant workspace. Check reading order, initial focus, safe actions and scroll restoration. The chosen row must stay visible after returning from details.

## 6. Give table columns explicit priorities

| Inventory | Essential at 80×24 | Add at normal width | Use extra space for |
|---|---|---|---|
| Recipes | Distinguishable recipe name, complete readiness label | Service and human-readable effective release | Relevant options or port, not internal configuration paths |
| Instances | Instance, state and usable endpoint | Recipe and uptime | Additional port mappings and longer names |
| Runtimes | Family, in-use version or mixed count, library count and target image state | Selected target when different | Candidate summary if already observed locally |
| Jobs | Operation, distinguishable target, state and concise progress | Stage or result counts, creation time | More stage detail, scoped short reference and full timestamp |

- Allocate widths from measured content and available cells. Reserve essential columns first. Let names and progress expand before introducing optional columns. Remove optional columns before shortening meaningful values. Never require horizontal scrolling for the next decision.
- Prefer `Needs preparation` over a truncated backend code, `Testing 2/3` over a cut-off sentence and `v1.6.7` over a path. Preserve `0`, `Unknown` and `Not checked` as different values. Do not manufacture estimates or candidate counts.
- Disambiguate collisions in shortened names, versions or IDs. Show full identity and endpoint in a selectable summary or details, including long IPv6 addresses. The displayed label is never a lookup key. Keep checked marks distinct from cursor selection.
- At wide sizes, do not preserve a fixed progress column that cuts off text while leaving unused space. At compact sizes, provide the same operations and full evidence on demand. Resize the presentation without reloading data.

Use Textual `DataTable` with stable row keys. Prefer `update_cell` for local changes and add or remove only affected rows when practical. Measure plain values with `rich.cells.cell_len` and styled values with `Text.cell_len`, not Python string length or markup length. Account separately for widget padding and borders. Use Rich overflow on a display copy only where shortening is allowed. Render paths, names and diagnostics as literal text, not interpreted markup. Check wide glyphs, combining marks, bracketed names and real widget clipping with Pilot.

**Acceptance:** Render long and similar names, mixed pins, full-length IDs, wide characters, IPv6 and partial results. Verify complete essential status labels, distinguishable selections and usable endpoints. Test Jobs with `Docker build · 0/2 passed` at 120 and 160 columns. It must fit or use a complete shorter phrase, never a cut-off word.

## 7. Separate normal operation, advanced settings and details

| Level | Purpose | Examples |
|---|---|---|
| Normal | Make the decision | Target, effective version, test selection, required work, changed defaults, risks and approval |
| Advanced | Change optional inputs | Alternate source checkout, supported data-root overrides, uncommon launch settings |
| Details | Inspect evidence without editing | Resolved paths, full pins, image identity, provenance, checks and diagnostics |

Use the same names and interaction in all reviews. Keep common choices inline. Do not bury optional test selection, the exact release choice, critical warnings or a prerequisite blocker in **Advanced…**. Put field errors at the affected field and indicate errors in a collapsed group. Expanding details must neither recompute the plan nor trigger network access. A separate deep inspection remains an explicit action.

Prefer `Select` for mutually exclusive choices, `SelectionList` for explicit target sets and `Collapsible` for inline advanced fields or evidence. Use a modal only for an independent decision that needs its own focus and return behavior. Use `RichLog` for bounded log display without replacing durable logs, a progress bar for measured totals and an indeterminate indicator otherwise.

**Acceptance:** A normal operation completes without opening either section. Changing an advanced value updates its visible summary and invalidates affected approvals. Collapsing a group never discards edits or hides a changed execution scope. Test keyboard return and a long diagnostic in a small dialog.

## 8. Use one review pattern for consequential operations

Use **select → configure and review → approve → execute → result** as a sequence of user decisions, not five screens. Prefer one review containing editable inputs and a live, read-only plan. Reuse layout and interaction rules. Keep planners, journal transitions and command guards domain-specific.

| Operation | Show before approval | Outcome boundary |
|---|---|---|
| Prepare recipe | Recipe, effective runtime, options, root, required image, downloads, conversions, reuse and known resource costs | Preparation does not start a service. |
| Start | Instance name, effective launch settings, endpoint, non-default inputs and blockers | Run fresh start preflight. Never infer authorization from dashboard readiness. |
| Build or test | Exact version or image, build source, selected recipes, shared prerequisites, network, disk and GPU effects | One combined approval for the displayed work. No publication or adoption of a candidate. |
| Prepare pinned image | Exact missing published tag, source and reuse or publication effect | Never substitute an untagged candidate or overwrite a competing publication. |
| Adopt or roll back | Recipe, current and proposed selections, eligible evidence and affected root | A separate explicit decision for each eligible change; preserve rollback evidence. |
| Archive, clean up or delete | Action, exact eligible targets, retained or blocked items, permanent effects and known sizes | Keep archive, record clearing, artifact disposal and recipe deletion distinct. Never silently widen a selection. |

- Auto-plan safe observations when a review opens and relevant inputs change. Remove redundant **Preview** steps, not a required active check or the actual approval. A review owns a revision. Obsolete results cannot enable submission.
- Show reuse separately from new work. Count shared downloads once. Unknown disk use is not zero. Keep safety-critical scope, costs and effects visible before approval; allow the report to scroll without hiding the exit.
- Bind approval to the exact plan. Prevent repeated activation while submitting. If a recheck changes the plan, show what changed and require a new decision. Retain valid input after errors. Preserve domain-specific confirmations for irreversible operations; do not add a generic confirmation after a valid approval.
- Show the recorded result, including partial completion. Details and logs stay reachable. A durable job can outlive a view only where the existing execution contract permits it.

### Combined approval across two journals

One user decision does not make two durable writes atomic. In [the combined build workflow](../../scripts/runtime_build_tui.py), `approve_runtime_build` can succeed before `approve_candidate_tests` fails or the process exits. Announcing a build ID identifies a record, not permission to execute the combined operation.

- For a combined request, start execution only after both approvals are confirmed for the reviewed scope, build key, attempt and test selection. If either write fails or its outcome is uncertain, stop submission and inspect the existing journals. Never fall through to **Build only** or automatically repeat a write.
- If only the build approval is confirmed, show **Build approval recorded** and distinguish **Test approval not recorded** from **Test approval unknown**. Preserve the build key and evidence. If both writes persisted despite an error, show the matching records without duplicating them or starting work on refresh.
- Recovery is explicit. Reuse a verified record only where existing guards permit it. Reconcile uncertainty before any retry; require a fresh review if scope or intended work cannot be established. On reopen, a build record alone does not prove a combined request. Do not invent a missing batch, infer consent to run or mislabel a legitimate build-only job. Keep journal formats unchanged.

### Review acceptance checks

For each operation, test Back with no mutation, valid approval, double activation, changed inputs, stale results, preflight refusal and a result with a safe exit. Use command spies to distinguish observing from executing. Include interrupted recording across both journals, a partially eligible cleanup and a passed test that is not eligible for adoption.

## 9. Use consistent terms without changing stored states

Use presentation mappings, not changes to CLI output, enums or journals. Share a term only where its meaning is the same. Use an ellipsis for an action that requires further user input, not for a final command.

| Label | Meaning |
|---|---|
| Prepare / Build / Test | Supply prerequisites / create a candidate image / evaluate an image against selected recipes |
| Inspect image / Check runtime | Inspect image evidence / run the applicable device or capability check. Do not label either as a recipe test. |
| Start / Stop | Change the lifecycle of a service, not an observation or log stream. |
| Adopt / Roll back | Explicitly change a recipe selection using verified evidence. |
| Retry inspection / Retry build / Review failed | Repeat an observation / request another build attempt / review only confirmed failed tests. |
| Review recovery / Reconcile | Explain uncertain work / perform the specific supported reconciliation, not an implicit retry. |
| Remove from My recipes / Archive / Delete | Reversible membership change / hide a retained record / permanently remove the stated resources. |

Separate **state**, **reason** and **action**. For example: `Blocked` · `Docker access expired` · `Reauthenticate and resume` only if safe. Use `Ready`, `Needs preparation`, `Already available`, `Running`, `Completed`, `Failed`, `Interrupted`, `Unknown` and `Not checked` where accurate. A successful build with one failed test shows both results; reuse is not a new build, and not tested is not passed.

**Acceptance:** Table, details, review, status, Help and action bar agree for the same observation. Table-driven tests cover all supported states, unknown values and partial results. Keep raw identifiers available in diagnostics. Never infer a command or eligibility by parsing display text.

## 10. Organize runtime operations around user intent

The family inventory is the entry point. Keep one row per family. Distinguish **In use** (actual recipe pins), **Target** (the selected baseline or exact version) and **Candidate** (an immutable build result). A target change is not adoption.

| Intent | Route and contract |
|---|---|
| Build latest | Select a supported family → **Build…** → **Build only**. Default to **Latest compatible stable**. Show the resolved version before approval. Do not require a recipe, model root, model files or GPU for build-only. |
| Build exact | In the same review choose **Exact release** and an available pin. Show source and resolved baseline. Switching modes recalculates the plan without changing a recipe. Keep exact selection usable if latest resolution fails. |
| Build and test | Select compatible recipes in that review. Show **Build & test N** and keep **Build only** independent of test blockers. Freeze approved targets, prepare shared inputs once and test sequentially against the same inspected image. |
| Test an image | **Test image…** → choose the exact compatible image → select recipes and approve. No rebuild. Support additional batches and failed-only retries without losing prior results. |
| Inspect versions | **Versions…** shows available pins, usage and local image observations. **Set target** changes only this family's operation target. Preserve explicit targets by identity across refresh. Mark a disappeared target unavailable; require a new selection. |
| Supply a missing pin | Normal recipe preparation includes required pinned work. Keep one explicit runtime-only **Prepare pinned…** path for users without a recipe. Use the existing separate publication review. Expose device checks for a specific target only. |

Use [existing build planners](../../scripts/runtime_build_plan.py) and [inventory selection](../../scripts/runtime_inventory.py). Never use the family base, a branch tip or a cached release as a silent fallback for failed stable resolution. Do not contact upstream on inventory selection. Avoid resolving latest for a pinned-only family. Radiance remains pinned-only; show its actual supported actions instead of candidate placeholders.

Keep compatible library members initially unchecked unless an explicit recipe entry supplies a target. Permit explicit one-off catalog or archived targets without enrollment. A successful test authorizes neither another recipe nor automatic adoption. Check attempt, batch generation, immutable image, checkout, installation and root where relevant. Retain historical trial recovery even when no fresh candidate is eligible.

**Acceptance:** Exercise both release modes, offline resolution, no recipes, no GPU, mixed pins, changed explicit targets, pinned-only families, missing prerequisites, incompatible images, a later batch, one failed test and changed verification evidence. Verify one build per combined operation, no additional build on image reuse and no automatic service start, candidate publication or pin change.

## 11. Resolve configuration once per scope

| Scope | Source and lifetime |
|---|---|
| Installation | Existing installed prefix, repository discovery and validated checkout. Never write preferences inside the replaceable app snapshot. |
| User | Existing preferences and supported path defaults. Do not add implicit persistence, a settings workspace or a new preferences format. |
| Recipe | Effective verified selection and supported launch defaults. Keep recipe configuration and personal membership separate. |
| Review | Explicit edits, operation target, selected recipes and applicable options. Keep transient input across related views; reset only on an explicit reset or incompatible scope change. |
| Execution | Immutable approved inputs. Recovery reads the saved scope rather than today's defaults. |

For editable fields, apply the most specific valid value: explicit review input, applicable recipe value, supported user default, then installation default. Respect fields fixed by the selected resource or recovery contract. Never silently substitute a different root, source or endpoint for an invalid explicit value. Reuse [path rules](../../scripts/paths.py) and [launch validation](../../scripts/launcher.py) rather than inferring paths from display text.

Show non-default values and their effects in the review. **Reset defaults** restores the applicable defaults for that review, clears dependent approvals and does not change saved preferences. Do not carry test selections, destructive selections or approval into unrelated work. New durable user preferences require a separate storage decision.

**Acceptance:** Test an installed snapshot and a checkout, alternate paths, missing or replaced directories, an edited draft during a handoff, reset, an unsupported option and an old job reopened after defaults change. Check that unrelated users, installations and recipes cannot inherit one another's overrides.

## 12. Refresh only affected observations

Item 2 defines when to refresh. This section defines the minimum safe scope. Model dependencies using existing resource keys and events. If shared dependencies cannot be identified safely, invalidate the relevant wider scope and explain the fallback in tests. Do not trade correctness for fewer reads.

| Event | Invalidate or update |
|---|---|
| Start or stop | Affected instance list, selected instance and related readiness where relevant |
| Preparation or removal | Affected recipe, known shared consumers and related inventory evidence; do not inspect nonmembers routinely |
| Runtime operation | Relevant family, target image and scoped job; update actual recipe selection only after adoption or rollback |
| Job progress | Changed row and visible details. Reorder only for meaningful state changes, preserving key, checks and scroll. |
| Membership or archive status change | Refresh library rows and family counts. Schedule routine readiness only for available, nonarchived members. Invalidate obsolete observations when eligibility ends. |
| Path or selection edits | Only dependent observations. Coalesce rapid edits, validate complete inputs and discard superseded results. |
| Resize or theme change | Presentation only. No readiness checks, history scans or upstream calls. |

An archived member remains visible in **My recipes** with an **Archived** label until explicitly removed. Separate the rows displayed from the set eligible for routine readiness at startup, on refresh and after catalog changes. Discard late readiness results for an entry that became archived. Do not automatically prepare, download or test it. Preserve supported, explicitly selected operations and all required ownership, dependency and deletion-safety checks regardless of routine readiness eligibility.

Audit `refresh_all`, `_operation_closed`, `_tick`, readiness resets, `JobsView.refresh_jobs`, table clearing and release discovery on path input. Keep the last usable observation visibly stale while checking; never use it as approval evidence. Avoid overlapping equivalent reads. Stop subscriptions on hide or unmount, refresh invalidated data on return and never cancel owned execution as a side effect. Keep full refresh for explicit scope changes or proven invalidation needs. Measure before adding caches or incremental complexity.

Use Textual reactive attributes and watchers for local changes, timers for visible polling and [workers](https://textual.textualize.io/guide/workers/) for blocking observations. Limit exclusive worker groups to supersedable reads with the same owner and purpose. A cancelled thread may still finish: compare the key and revision on the UI thread before applying any result. Keep downloads, builds, tests, adoption and deletion outside those groups. A watcher may request an observation, never execution.

**Acceptance:** Use fake clocks or controlled completions and instrumented readers. Compare observation counts against the baseline for a single progress update, rapid path edits, one changed recipe and idle tabs. Verify bounded in-flight work, no reads on resize, no polling hidden or terminal jobs, no old result replacing a newer one and fresh guarded checks before execution.

## 13. Explain blockers and recovery consistently

Show **what happened**, **why**, **what changed or remains uncertain** and **the next safe action**. Put expected blockers inline. Preserve full sanitized diagnostics and relevant logs in details. Never show credentials, tokens or raw tracebacks as the primary message.

| Evidence | Presentation and permitted action |
|---|---|
| Observation failed | Report unavailable information, not a missing resource. Offer **Retry inspection** without mutation. |
| Known prerequisite missing | Explain the requirement. Include safe preparation in the reviewed work or identify the concrete blocker. |
| Credentials required | For blocked reads, offer **Authenticate and inspect** even without a selection. Reserve **Reauthenticate and resume** for a recorded job that can continue safely. Neither action is a generic retry. |
| Proven preflight refusal | State the proven scope of non-execution. Preserve editable input and offer correction. |
| Interrupted combined approval | Show the confirmed build and test records separately. Report missing or uncertain evidence as in item 8. Do not offer a build-only fallback as recovery. |
| Confirmed failure or partial success | Show per-stage and per-recipe outcomes. Offer a scoped retry only for known eligible work. |
| Interrupted or uncertain mutation | Preserve evidence. Explain what may have changed. Offer **Review recovery** or the applicable **Reconcile** action; never retry blindly. |
| No safe automated action | Explain what evidence is missing and how to inspect it. Keep exit and logs available. |

**Acceptance:** Simulate permission refusal, daemon replacement, missing records, corrupt observations, late failure, partial deletion and replay. Confirm that no message claims safety beyond the recorded evidence and no retry repeats an irreversible or already completed stage.

## 14. Reduce application chrome

Keep the four tabs visible on the dashboard. Put version and application information in Help if the title adds no operational information. Remove redundant titles, empty padding, repeated borders and nested boxes. Keep enough separation to distinguish selection, content and commands. Do not fill empty space with instructions or expose advanced controls merely because there is room.

Use one visual hierarchy: active tab, concise heading, normal values and quieter metadata. Give logs, inventories and reports extra height. Keep modal content within the available viewport. Do not scale margins, dialogs or empty panels indefinitely on large screens.

**Acceptance:** Compare visible resource rows and useful report or log lines at the same dimensions before and after. No duplicated footer, decorative header displacing controls, hidden safe exit or extra shell step to reach a common action.

## 15. Enforce workflow and usability regressions

Record the baseline with isolated fixtures before changing the shell. Count intentional commands from an already selected resource, not pointer travel, typing, waiting or authentication. Report exceptional interactions separately. Do not optimize a count by skipping required review or hiding a safety warning.

| Normal case | Expected path |
|---|---|
| Latest build, no tests | **Build…** → **Build only**; two actions with valid defaults |
| Ready recipe | **Configure launch…** → **Start** with valid defaults |
| Missing prerequisites | **Prepare…** → **Prepare** for one unchanged reviewed plan |
| Job inspection | Select Jobs → **Open job**; no second history picker |
| Instance logs | Select Instances → **Logs** for the selected instance |
| Existing candidate | **Test image…** → choose image and targets → approve once, no build |
| Combined operation | **Build…** → select targets → **Build & test N**; one review for all effects |

Track visible action count, route depth, handoffs, alternative entry points, approvals, visible rows, unreachable controls, focused resource identity and backend calls. Use hard checks for the explicit paths, declared transitions, safe exits, full labels, approval boundaries and zero unintended commands. Report other measurements as before/after evidence, not arbitrary global thresholds. Keep metrics in test output or review evidence, not runtime telemetry.

**Acceptance:** Add negative fixtures for a bypassed route, stale generated output, unadvertised duplicate action, clipped hit target and a disabled action reachable through a shortcut. Cover keyboard and pointer paths. Use deterministic signals with timeouts, not sleeps. Screenshots complement, not replace, Pilot assertions.

### Hypothesis and Pilot test responsibilities

Use [Hypothesis strategies](https://hypothesis.readthedocs.io/en/latest/reference/strategies.html) for generated inputs and [stateful testing](https://hypothesis.readthedocs.io/en/latest/stateful.html) for sequences. Test the production policy functions, not a mock implementation of them. Express expected invariants independently of the code that computes the result. Keep the model smaller than the application.

| Owner | Generated cases | Invariant |
|---|---|---|
| 1A · `tests/test_ui_navigation_properties.py` | Valid small registries, shuffled declarations, one deliberately invalid edge, duplicate labels, overlapping shortcuts and changed resource keys | Resolution is deterministic or refused. A valid permutation preserves ownership, routes and generated output. A forbidden handoff cannot dispatch. |
| 1B · `tests/test_ui_layout_properties.py` | Pane widths around fit thresholds, variable padding, long labels, wide and combining characters, empty or mixed action sets | Visible and overflow IDs are disjoint, complete and ordered within their groups. Measured controls fit; if a safe confirmation cannot fit, it is unavailable. No ambiguous destructive label. |
| 1C · `tests/test_ui_observation_properties.py` | Out-of-order observations, changed roots, scope switches, visibility changes and authentication outcomes | Only the applicable revision can update the active view. No passive event authorizes work, prompts or cancels execution. |
| 3A–3C · workspace-owned tests | Membership and deletion sets, candidate selection and generation changes, job filters and checked keys | Unlisting cannot delete data. Tests never widen approved targets. Archive and cleanup never silently include a hidden or ineligible key. |
| Lead · `tests/test_ui_workflow_properties.py` | Bounded sequences of selection, review, edit, Back, resize, refresh, authentication, superseded completion and repeated submission | No navigation side effects, stale approval, duplicate submission or implicit target substitution. Return restores a valid origin or the documented safe fallback. |

- Use `@given` for independent inputs. Generate meaningful valid states first, then vary one constraint for rejection cases. Cover exact boundaries with explicit examples. Do not rely on random sampling to exercise every declared route or critical refusal.
- Use `RuleBasedStateMachine` for the lead's sequence tests. Drive the real resolver and revision checks with fake observations and a recording command sink. Expose the machine's `TestCase` to pytest. Initialize all mutable state per example. Never launch a live Textual app or external process for every generated step.
- Start with a repeatable bounded check profile for these tests: `derandomize=True`, `database=None`, `max_examples=50` for pure properties and `max_examples=20`, `stateful_step_count=15` for sequences. Keep shrinking and health checks enabled. Measure the cost and justify changes. No persistent examples, absolute paths or random seeds in generated documentation.
- On failure, capture the minimized example or action sequence. Add a named deterministic regression for a confirmed defect. Replay UI-specific traces with `App.run_test` and Pilot using `press`, `click` and `resize_terminal`. Check real labels, focus, clipping and command counts at item 17 geometries. Keep ordinary pytest scenarios for known high-risk cases.
- The existing screenshot generator owns reference SVGs. Do not generate random golden files. The three layers answer different questions: policy invariants (Hypothesis), real interactions (Pilot) and visible layout drift (SVG checks).

## 16. Use restrained semantic color

Use [Textual theme roles](https://textual.textualize.io/guide/design/) and a shared mapping. Avoid per-widget RGB values. The hues below are examples for a default theme, not fixed colors for every terminal.

| Role | Typical treatment | Use |
|---|---|---|
| Interaction | Blue primary accent plus a distinct focus cue | Active tab, focus, primary action. Keep cursor selection distinct from checked membership. |
| Success | Green status text | Confirmed ready, available, passed or completed |
| Activity | Cyan or teal status text | Building, downloading, testing and starting |
| Attention | Amber text and a specific reason | Needs preparation, blocked or partially complete |
| Failure or danger | Red on the relevant label or destructive confirmation | Confirmed failure or permanent deletion, not ordinary cancellation |
| Neutral | Theme foreground and legible secondary text | Names, identifiers, timestamps, unknown and not checked |

Color the meaningful label, not entire resource rows. Do not assign workspace colors, animate routine progress or use green as an invitation to execute. Preserve a readable textual state, keyboard focus marker and checked indication without color. Validate contrast on normal, highlighted and focused surfaces. Use [color-independent meaning](https://www.w3.org/WAI/WCAG22/Understanding/use-of-color.html) and [4.5:1 normal text contrast](https://www.w3.org/WAI/WCAG22/Understanding/contrast-minimum.html) as design benchmarks for controlled themes, not a guarantee about user terminal palettes.

Use Textual theme roles such as `$primary`, `$text-success`, `$text-warning` and `$text-error` on suitable surfaces. Choose a contrasting activity role per theme. Apply Rich spans only to meaningful text fragments; retain native cursor, selection and focus styling. Do not hardcode a separate palette inside each widget.

**Acceptance:** Inspect dark, light and color-free presentations of a mixed-status inventory, focused control, selected error row, active progress, partial result and destructive review. Assert meaningful text and focus without checking hardcoded RGB values. Check selected and disabled text for readability.

## 17. Design for a workstation and handle resizing safely

Terminal defaults differ. [Windows Terminal](https://learn.microsoft.com/en-us/windows/terminal/customize-settings/startup) specifies 120×30, [Konsole](https://github.com/KDE/konsole/blob/master/src/profile/Profile.cpp) specifies 110×28 and [WezTerm](https://github.com/wezterm/wezterm/blob/main/config/src/config.rs) specifies 80×24. These are starting geometries, not usage statistics. Base layout on actual available cells, including height, rather than emulator identity.

| Geometry (columns × rows) | Contract | Required coverage |
|---|---|---|
| 120×30 | Primary design and documentation reference | All changed workflows, normal reviews and representative generated screenshots |
| 110×28 | Standard desktop | All four inventories, common reviews and bar fit |
| 100×26 | Compact desktop | Column-priority and body-height checks, representative review |
| 80×24 | Minimum fully supported | All essential interactions, safe exits, confirmations, scrolling, focus and overflow |
| 160×45 | Expanded workstation | Useful added detail, longer progress and logs, no new actions solely due to size |
| Width below 80 **or** height below 24 | Undersized, not a full application layout | 79×24, 80×23 and 60×20: safe handling and recovery only |

Declare `HORIZONTAL_BREAKPOINTS` and `VERTICAL_BREAKPOINTS` on the Textual app for screen-wide TCSS classes. Use thresholds for actual layout changes, not one hardcoded layout per test size. Handle narrow width and short height independently. Use the measured content region for an individual table, modal or bar: a wide terminal can contain a narrow dialog. TCSS controls presentation; the shell also guards input below the minimum. No independent terminal-size polling loop.

Below the minimum, show the current, minimum and recommended size when space permits. Block hidden actions and approvals, including shortcuts and pointer events. Preserve safe quit behavior and active-worker restrictions. Do not discard inputs, cancel execution, accept a pending confirmation or replay a key on resize. Restore the same view, stable selection and safe focus automatically when space returns. Revalidate changes that occurred while covered. Repeated threshold crossings must not stack overlays.

**Acceptance:** Resize across both boundaries during editing, approval, progress and recovery. Verify no mutation due to resizing and no hidden activation. Adapt existing small-geometry workflow tests to 80×24 or 120×30 without dropping their behavioral assertions. Keep separate undersized tests. Do not require the ordinary interface or screenshots to fit 60 columns.

## Delivery plan

### Dependency graph

```mermaid
flowchart TD
    base["0 · Baseline, contracts and test setup"]
    routes["1A · Navigation and Mermaid"]
    views["1B · Textual and Rich presentation"]
    access["1C · Access and observations"]
    shell["2 · Integrate shell and prove one workflow"]
    recipes["3A · Recipes and Instances"]
    runtimes["3B · Runtimes and candidate tests"]
    jobs["3C · Jobs and management"]
    join["4 · Join workflows and enforce checks"]
    review["5 · Independent review and release checks"]
    base --> routes
    base --> views
    base --> access
    routes --> shell
    views --> shell
    access --> shell
    shell --> recipes
    shell --> runtimes
    shell --> jobs
    recipes --> join
    runtimes --> join
    jobs --> join
    join --> review
```

This diagram schedules implementation work. The user-facing navigation diagrams in item 3 are generated from code. Stages 0, 2, 4 and 5 run sequentially; stages 1 and 3 each have up to three independent packages. Each join waits for all three packages.

The critical path is the shared contract, one working end-to-end example, the slowest workspace migration and integrated verification. Do not split by proposal number: items 1–4 and 12 affect the same event handlers, and items 5–17 apply across workspaces. A stream is a scope of work, not a requirement to start a separate process.

### Coordination rules

- Never exceed **three concurrent streams**, including active implementation, research or review. No nested delegation. With three workers, the lead coordinates only. Use one or two streams if memory, tooling or dependencies require it. Run heavyweight checks sequentially, never one full suite per worker at once.
- One writer per isolated checkout, all based on the same accepted checkpoint. If isolated checkouts are unavailable or not authorized, serialize writes. Do not stage, commit, publish, delete worktrees or alter user resources without authorization. Make this plan and the agreed contracts available to every worker, including when the plan is not tracked.
- Each package owns its listed files and matching tests. Paths below are relative to `scripts/` unless qualified. Proposed file names are boundaries, not mandatory extra layers. The lead owns shared interfaces, assembly, `scripts/check.sh`, `tests/conftest.py`, common fixtures, screenshot generation, generated assets and documentation. No concurrent edits to those files.
- Each worker starts a behavior change with a failing CPU regression for the intended reason, implements it and reruns the relevant checks. Preserve useful existing assertions. Report changed paths, checks and results, required integration hooks, unresolved risks and any missing review cases. Hand off a reviewable diff, not an assertion that work is complete.
- If a boundary is insufficient, stop that dependent change. Send the lead the failing example and the smallest proposed contract adjustment. The lead integrates and tests the shared change once, then supplies the same updated checkpoint to affected streams. Do not copy shared code, patch another lane's files or depend on unpublished code.
- Treat each parallel group as one integration unit. The lead reviews and applies contributions one at a time, runs focused checks after each and runs the combined gate before starting the next group. Do not publish intermediate states with duplicate controls, missing handlers, partial access changes or stale generated documentation.

### 0. Baseline and contract freeze — sequential

**Owner:** lead. **Inputs:** this plan and the current working tree. **Requirements:** 3, 8, 9, 11, 15, 17.

1. Verify the working tree, interpreter, pinned development tools and CPU checks. Record any pre-existing failures separately. Capture representative renders and item 15 measurements with isolated fixtures for the four workspaces, launch, preparation, build review, active job, failure and deletion review.
2. Inventory routes, bindings, modal results, implicit redirects, worker lifetimes, authentication calls and refresh triggers. Assign each supported behavior to one owner and map every control to keep, merge, relocate or remove. Include nonmember data management, pinned-only families, old trials and interrupted cleanup. Resolve an unowned path before removing a control.
3. Agree on the following minimal contracts with examples and test fixtures. Put the actual shared type definitions in one import-safe location, such as `ui_contracts.py`, or reuse existing types without creating import cycles. Do not import the dashboard from the registry. Avoid moving journal types just for a UI redesign.
4. Agree on workspace-owned declaration files, stable IDs, action labels, route targets, fixture locations and screen factory signatures. Keep their composition in one place. Establish a test harness for injecting simulated clocks, Docker access, observations, screen results and command spies. Reuse [the existing screenshot fixtures](../../scripts/generate_tui_screenshots.py) where practical.
5. The lead adds `hypothesis==6.173.3` to [dev-requirements.txt](../../dev-requirements.txt) and installs the development set using the [project setup](../project-instructions.md#development-dependencies-and-checks). Keep Hypothesis out of `pyproject.toml` runtime dependencies, the [installer](../../scripts/install.py), production imports and container requirements. The [CPU workflow](../../.github/workflows/check.yml) already installs this development file. Use normal pytest collection, not optional skips or a separate CI job.
6. Provide the shared Hypothesis settings and minimal reusable strategies under `tests/`. Keep Hypothesis storage out of version control. Verify a generated property against the gate 0 contracts runs under Python 3.14 with the pinned pytest. Confirm that a runtime-only installation can still import the launcher without Hypothesis.

| Boundary | Producer → consumer | Required contract test |
|---|---|---|
| Action and route | Workspace declaration → registry → adapter | Stable owner, ID, source, applicable context, availability with reason, ordered category, destination or local effect and return policy. No duplicate handler or accidental fallback. |
| Navigation result | Active view → shell | Typed request or dismissal with scoped identity, origin, revision and focus token. Back and a recorded job result are distinct from cancellation. |
| View presentation | Resolved actions and observed state → bar, table and review | Visible and overflow actions partition the available set. State label, severity, reason and next action agree. No dependency on live services. |
| Access | Foreground command or passive reader → access policy | Direct, cached, interactive-required, refused and indeterminate outcomes are distinguishable. Commands remain bound to the approved endpoint and daemon. |
| Instance identity | Serving creation or internal listing → shell → Logs or Stop | Bound Docker endpoint, daemon ID and full container ID, never a display name. Reject replacement during authentication or before the first post-launch listing. Preserve public CLI output. |
| Blocked observation | Access policy → active view → foreground inspection | `interactive-required` enables **Authenticate and inspect** without a row or approvable plan. A successful challenge repeats only the applicable read. No retry loop or command submission. |
| Observation | Resource event → visible subscriber | Key, generation, visibility, freshness and outcome. An older result cannot overwrite a newer selection. |
| Job handoff | Operation owner → Jobs and back | Scoped key or compound key including both build and test references. Test same ID in different scopes, unavailable evidence and saved retry inputs. |
| Combined submission | Runtime approval writer → Jobs | Independent evidence for build and tests: confirmed, absent or unknown. Include fixtures for failure between writes, uncertain persistence and a legitimate build-only record. |
| Review | Planner → renderer → existing executor | Explicit inputs, approved revision, effects, blockers, evidence and outcome. No generic executor or transferable approval token. |

**Gate 0:** The lead supplies a common base, file allocation, route inventory, runnable contract fixtures and a tested development environment. Each package can run its tests without another worker's branch. A public contract change or dependency beyond the approved development-only Hypothesis addition requires a decision before proceeding.

### 1. Build the foundations — up to three streams

These packages depend only on gate 0. Keep new facilities independently testable. Do not have three workers wire competing changes into `tui.py`.

#### 1A. Routing and validation

- **Own:** `ui_navigation.py`, `ui_actions.py`, `generate_ui_graph.py`, corresponding pure tests such as `tests/test_ui_navigation.py` and `tests/test_ui_actions.py`. Requirements 3, 9, 15.
- Implement declaration validation, deterministic resolution, scoped shortcuts, return policies and action descriptions for Help. Make the generator accept the same registry as dispatch. Test deterministic Markdown and Mermaid output, invalid graphs and stale `--check` results in temporary directories.
- Provide the narrow navigation-bypass check and route tracing test hook. Keep the validator strict against completed declarations; do not fabricate placeholder routes to make a partial graph pass. The lead activates full production enforcement at gate 4.
- **Handoff:** example declarations for a root, modal and scoped job handoff; pure tests for enabled, disabled, missing, ambiguous and stale contexts. Do not publish generated files from this stream.

#### 1B. Presentation and responsive layout

- **Own:** shared layout and presentation modules, for example `ui_layout.py`, `ui_bar.py`, `ui_presentation.py`, and dedicated component tests. Requirements 4–9, 13, 14, 16, 17.
- Implement measured column and bar layout, workspace body and summary, reusable review sections, semantic labels and theme roles. Provide a reusable undersized presentation and a small test app, not changes to the real dashboard. Keep action ownership and command eligibility outside the renderer.
- **Handoff:** examples for a root, review and management mode. Verify item 17 geometries, both themes, color-free meaning, overflow, mouse hits, focus, long diagnostics and width-only or height-only resizing. Test repeated updates without layout jumps.

#### 1C. Access and observation policy

- **Own:** isolated access and observation helpers, focused tests, and the internal instance identity and command-construction interfaces in [launcher.py](../../scripts/launcher.py) and [launch.py](../../scripts/launch.py). Requirements 1, 2, 11–13. Do not edit `tui.py`, change install behavior or rewrite all Docker commands mechanically.
- Trace command construction through to actual invocation, including [pinned Docker identity](../../scripts/pinned_docker.py). Ensure the selected access path applies to the command, not just a successful probe. Reject endpoint or daemon changes. Distinguish an authorization requirement from an absent image, unavailable daemon and ambiguous failure. Keep credential prompting injectable and outside workers.
- Provide the internal instance observation, launch-result and lifecycle interfaces in [launcher.py](../../scripts/launcher.py). Carry the verified `ServingContainer` identity from [serving_start.py](../../scripts/serving_start.py) through `start_with_facts` to the TUI without changing existing CLI callers, name-based CLI syntax or listing fields. Return untruncated IDs from internal listing and target Logs and Stop by ID. Supply same-name replacement and blocked-listing fixtures to stage 2.
- Provide keyed observation invalidation, stale-result rejection and visibility rules using existing workers and events. Reuse domain identities and configuration validation. Do not introduce a second job store, global cache or event bus.
- **Handoff:** simulated access and observation tests plus existing launcher, doctor, readiness, CLI and Docker binding regressions. List any required domain-specific integration changes for the lead. Do not silently change noninteractive CLI behavior or remove `authenticate`.

**Gate 1:** Integrate compatible helpers and their tests. Run all three item 15 foundation property files with the agreed settings. Review the native `Footer` prototype, measured Rich widths and API choices against the pinned Textual version. Verify import safety, no circular imports or eager environment access, and unchanged behavior on paths not yet migrated. Resolve contract disagreements here, not separately in each workspace.

### 2. Integrate the shell and one vertical workflow — sequential

**Owner:** lead. **Depends on:** all gate 1 contributions. **Own:** `tui.py`, shell adapter, registry composition, `job_progress_tui.py`, cross-workspace fixtures and tests, and any approved shared command seams.

1. Connect the registry to native Textual action dispatch, the screen stack, TCSS breakpoints, root navigation, Help, focus restoration, foreground authentication, visible-subscriber lifecycle and stale-result handling. Remove the startup prompt only with noninteractive passive paths and a tested foreground alternative. Preserve worker ownership and quit guards.
2. Wire the 1C identity through `launch_recipe`, `_launch_finished`, instance rows and pending Logs and Stop actions. Prove **Instances → Logs → Back** with keyboard and pointer input, the correct service endpoint, one shared lower bar, correct focus and no covered shortcuts. Closing logs ends the reader, not the service. Wire **Authenticate and inspect** at view level, independently of selection and approval.
3. Establish the job contract before splitting work. `JobsView` owns canonical details and management. Recipe and runtime modules own generation of domain-specific review inputs, result sections and scoped intents. Agree on adapters for `PreparationJobsScreen`, `PinnedJobDetailsScreen`, `RuntimeJobsScreen` and `CandidateTestScreen`. Do not require Jobs to import and drive another workspace's widgets. Move shared identity types only if needed to break a cycle.
4. Prepare workspace-local route declarations and registration points. Keep legacy screen behavior reachable during migration. Restrict new navigation to the adapter; record remaining old calls for removal at gate 4. Ensure all changed paths use safe access before enabling them.
5. Coordinate the minimum-size guard with the screenshot generator. Its 100×23 fixture would otherwise render a resize notice. Move representative screenshots to 120×30 and adapt affected workflow fixtures in the same integration change that activates the guard. Preserve small-size recovery checks.
6. The lead owns the item 15 stateful test. Exercise the integrated action and observation contracts first, then extend its sequences to the actual domain actions during stage 4. Keep workspace properties with their assigned streams.

**Gate 2:** Run the real dashboard Pilot path at 120×30 and 80×24, resize below and above minimum, and check the installed app imports all new modules. Run launcher, job-progress and workspace regressions. Provide an integrated, working reference route, tested registration points and representative test fixtures to the three workspace streams. Freeze shared files during stage 3.

- Start Instances without credentials or selectable rows. Exercise the contextual action, cancellation, refusal, a successful listing and an unrelated Docker failure. No automatic prompt, Logs or Stop. Repeat with a blocked preview fixture: only the new observation may enable a separate approval.
- Replace a container with one of the same name between launch and first observation, and again while authenticating for Logs or Stop. Assert no handoff, log attachment or stop command targets the replacement. Test a daemon change and an unverifiable ID as refusals. In the positive case inspect the actual command arguments for the original full ID.

### 3. Migrate complete workspaces — up to three streams

Start only after gate 2. Each stream applies the common interaction, presentation, observation, authentication and safety rules to its own screens. Each owns its workspace declaration module and focused tests. A worker may exercise another workspace through the agreed public boundary, but must not edit its implementation. Supply integration requests separately.

#### 3A. Recipes and Instances

- **Own:** recipe and instance sections of `tui.py` (sole writer of that file in this stage), `recipe_library_tui.py`, `preparation_tui.py`, `removal_tui.py`, recipe and instance declarations. Do not modify the shared adapter in parallel. Requirements 1–9, 11–17.
- Complete the reference Instances path, logs and stop handling. Migrate recipe inventory, membership, readiness, launch, preparation, data management and removal. Use item 5 primary actions and shared review semantics. Keep preparation separate from launch and unlisting separate from deletion.
- Replace broad refreshes with scoped updates. Preserve optional assets, recipe-specific options, explicit roots, command preflight, foreground launch selection and unchanged CLI behavior. Supply scoped preparation progress, result and retry information to Jobs.
- Separate display membership from readiness scheduling in `_apply_library` and its callers. Test an enrolled archived recipe at startup, refresh and a membership change: visible and labeled, zero routine probes, no stale readiness applied, explicit operations and ownership checks still available. Verify an active eligible member still receives readiness checks.
- Adapt the [preparation authentication regression](../../tests/test_preparation_tui.py) to start with disabled approval. **Authenticate and inspect** must preserve edited inputs and recalculate the preview without preparing anything. Verify that only a separate approval of the current plan can execute.
- **Tests:** `tests/test_tui.py`, `test_readiness_tui.py`, `test_recipe_library_tui.py`, `test_preparation_tui.py`, `test_removal_tui.py` under `tests/`. Include an empty library, a nonmember, an unavailable recipe, data-root typing, a lost instance, safe launch cancellation, a changed deletion plan and a failed job handoff.

#### 3B. Runtimes and candidate workflows

- **Own:** `runtime_inventory_tui.py`, `runtime_build_tui.py`, `pinned_runtime_tui.py`, `candidate_images_tui.py`, `candidate_tests_tui.py`, `runtime_candidate_device_tui.py`, `runtime_trial_tui.py`, `runtime_trial_run_tui.py` and runtime declarations. Requirements 1–17, especially 8 and 10.
- Work in small increments: family/target and review entry, exact/latest planning, optional tests and image reuse, then pinned checks and historical recovery. Do not split `RuntimeBuildReview` and its `CandidateTestScreen` base across simultaneous writers.
- Supply build, pinned and test result sections to Jobs using the agreed contract. Keep immutable attempts, batch generation history and adoption evidence intact. Replace caller-dependent screen effects with explicit review, saved result and recovery intents.
- Own the submission side of item 8. Inject failure after recording the build but before the batch write, and a lost response after the batch write. Check journal evidence and the exact key sent to Jobs. Assert no automatic build, test, duplicate approval or silent downgrade. Include changed installation and root identity.
- **Tests:** `tests/test_runtime_inventory_tui.py`, `test_runtime_build_tui.py`, `test_candidate_tests_tui.py`, `test_pinned_runtime_tui.py`, `test_runtime_trial_tui.py` under `tests/`, plus relevant planner and candidate regressions. Exercise every item 10 case. No repository synchronization, real trial, publication or image mutation.

#### 3C. Jobs, details and management

- **Own:** `jobs_tui.py`, `job_archive_tui.py`, `job_cleanup_tui.py`, Jobs declarations, a Jobs details module if needed and focused Jobs tests. Requirements 1–9, 12–17. Consume domain sections using gate 2 fixtures until the real providers are integrated.
- Use one details destination for any given operation. Keep both scoped keys for compound jobs, display sections only where applicable and distinguish progress from per-recipe success. Respect historical and malformed records. Keep scoped recovery available without creating a second build or recipe configurator.
- Own the presentation and recovery side of item 8. Use the gate 0 fixtures to test missing, unreadable and confirmed batch evidence, reopening without transient context and a real build-only record. Preserve the scoped build and expose only evidence-backed recovery actions; do not synthesize a test record.
- Separate browsing from management. Check marks never follow cursor movement. Define the scope of **Select finished** using the current filter; changing filters must not cause hidden targets to enter an approval silently. Show the exact reviewed set, exclusions and reasons. Revalidate archive and cleanup separately. Preserve active jobs, shared assets, adoption and rollback evidence, disposal intent and replay guards.
- **Tests:** `tests/test_jobs_tui.py`, dedicated details and management tests, and existing archive, cleanup, history and trial retirement regressions. Cover a hidden active job, terminal polling stop, equal-looking keys, partial results, resume refusal, records disappearing during review, keyboard selection, stale eligibility and Back from each origin.

**Gate 3:** Each worker submits focused passing checks and evidence from both main geometries. The lead joins the streams on the gate 2 base, resolves registration and factory wiring once and verifies real providers against the same fixture contracts. Unresolved collisions, placeholder providers, missing recovery actions or conflicting ownership block promotion.

### 4. Join workflows and enforce the graph — sequential

**Owner:** lead. **Depends on:** all workspace packages. No parallel rewrites of routing or generated files.

1. Run end-to-end Pilot cases using actual integrated screens with simulated services. Cover Recipes → preparation → Jobs → retry review → Back, Recipes → exact Instance → Logs, Runtimes → combined build → Jobs → failed-only review, later tests on the same image, pinned preparation, historical recovery, adoption review and guarded cleanup. Verify return paths from both normal tab selection and scoped handoffs.
2. Exercise both combined-approval failure boundaries from 3B through the real Jobs view, including reopening and explicit recovery. Check both journals and command counts against a normal combined request and a build-only control. Repeat sensitive paths with expired credentials, changed endpoint, root, image, attempt or generation, late completion, modal focus, resize and missing resources. Assert at most one submission of the reviewed operation per approval, including multi-stage work, no stale selection reuse, no unrequested mutation and no focus theft.
3. Reconcile the route inventory against the production registry and observed transitions. Remove temporary bridges, superseded menus, obsolete bindings, permanent authentication and refresh controls, legacy redirects and duplicate history pickers only after coverage exists. Verify the full graph has no placeholders or undeclared exceptions.
4. Wire the graph check into `scripts/check.sh`. Regenerate navigation, action reference and representative screenshots from the integrated code. Update [README](../../README.md), [launcher guide](../launcher.md) and [project instructions](../project-instructions.md) as needed, including minimum size, access behavior and generation commands. Check SVG legibility at documentation width and confirm screenshots do not show a resize notice.

**Gate 4:** All cross-workspace paths, property tests and validators pass with production registrations. Check Mermaid projections against the registry and inspect rendering separately from `--check`. Compare item 15 metrics to the baseline and explain regressions. No route relies on a test double in production. All new runtime modules work from an installed snapshot as well as a checkout.

### 5. Independent review and release checks — sequential

Use one fresh reviewer at a time against the integrated diff. Review identity and approval safety, execution uncertainty, navigation and return behavior, passive refresh and access, compact rendering, uncovered cleanup paths and test gaps. The lead verifies findings, adds a failing regression for each confirmed behavioral defect, fixes it and reruns the affected checks. Stop for an explicit decision on unresolved domain rules, new dependencies or incompatible contract changes.

## Release checks

Use the repository virtual environment and Python version from [project instructions](../project-instructions.md). Run focused tests during implementation. Run the following from the repository root once the generator is integrated; rerun the full gate after final fixes. Generate files with their scripts, never by hand.

```bash
.venv/bin/python -m pytest -q tests/test_ui_*_properties.py
.venv/bin/python scripts/generate_ui_graph.py
.venv/bin/python scripts/generate_tui_screenshots.py
.venv/bin/python scripts/generate_ui_graph.py --check
.venv/bin/python scripts/generate_tui_screenshots.py --check
.venv/bin/python -m pytest -q tests/test_documentation_links.py
bash scripts/check.sh
git diff --check
git status --short
```

- Review every changed or new file, including untracked outputs not covered by `git diff --check`. Verify only intended files changed, agents left no unrelated patches, and documentation corresponds to the shipped interaction model.
- Report the integrated test results, property and stateful test coverage, geometry and theme coverage, Mermaid preview status, before/after observations, unresolved findings and remaining workstation-only checks. Treat a failed or interrupted check as unverified. Keep publication separate from implementation approval.
- **Operator-only follow-up:** On an explicitly authorized workstation, verify actual terminal restoration after foreground authentication, Docker identity, workstation sizing, build-only and later testing on the same image. Adoption, rollback and deletion remain separate opt-in operations. CPU tests do not establish those workstation outcomes.
