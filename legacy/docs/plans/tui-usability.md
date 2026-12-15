# Terminal dashboard usability plan

Make the next action visible on the selected recipe, instance, or build. Keep **Prepare → Start** as the everyday flow and **Build → Verify → Use for this recipe** as the runtime evaluation flow. These are separate operations with separate approvals, not a wizard that runs them all.

## Findings

### Strata v0.2.30: verification blocked before recipe discovery

The successful `strata/v0.2.30-rocm10.2.0-fc6c05ef2e3c` job on the workstation was approved against source commit `885dc71fa293`. The installed snapshot records `b8cb252acc3c`. The installed catalog contains three Strata recipes. Calling `trial_recipes()` through the installed launcher reproduced the screenshot error without Docker or a GPU. The code rejects the installation binding **before** it discovers compatible recipes. The disabled picker is not evidence that zero recipes support v0.2.30. The job record says the image built; this inspection did not establish whether the image is still present or whether any recipe passes smoke verification.

In [trial status](../../scripts/runtime_trial_status.py), `_successful_build()` calls `bind_trial_installation()` before catalog discovery. The [build plan](../../scripts/runtime_build_plan.py) checks commit, checkout path, registry, clean-install status, and the recorded installation stamp. The [screen](../../scripts/runtime_trial_tui.py) uses the same empty picker for a failed lookup and a successful lookup with no matches. A reinstall is not a general recovery for an old job: the job can also be bound to the exact stamp bytes, even when the commit matches.

With the current launcher, start a new build preview from a clean checkout that matches the current installation. Confirm the resolved candidate before building. A new latest-compatible lookup is not a way to request the same v0.2.30 candidate by exact identity.

### Dashboard-wide friction

| Area | Evidence | Design change |
| --- | --- | --- |
| Recipes | The table puts Readiness after long identity, model, and release columns. Global shortcuts are prominent; most have no visible row action. Refresh preserves the cursor position rather than the recipe identity. | Put **Readiness** and **Name** first. Keep exact model metadata in readiness details and show the next action for the selected recipe. Preserve selection by recipe ID. |
| Instances and logs | The dashboard already selects a new instance after Start. Logs start without a status, jump to the end on every update, and do not explain when the stream ends. | Keep the launch handoff. Show service link, **Logs**, and **Stop** by the selected instance. Distinguish no instances from an unavailable or stale instance list. Show log connection/exit state and let users read history without losing their position. |
| Runtimes | Checkout, prefix, family, release, and four actions compete with the review. A CPU-only headless layout probe found the **Runtime jobs** button outside the viewport at 60×20 and only three review rows at 80×24. | Default the valid installed checkout, show it as a scope summary, and put editable checkout and provenance under **Details**. Select the source mode explicitly (exact pinned release or latest compatible), then use **Preview build**. Open a separate review with a scrollable body and a reachable **Build image…** action. Selecting a mode does not look upstream. |
| Jobs | `j` opens different views on Recipes and Runtimes and does nothing on Instances. Preparation and runtime jobs also have different scope and refresh behavior. | Show **Preparation jobs** on Recipes and **Build jobs** on Runtimes. Keep `j` as a shortcut for those entries; leave Instances focused on running services. Keep the backends and reconciliation rules separate. Show scope, age/state, and the next action before the log. |
| Verify | The documented path is Runtimes → Runtime jobs → Verify modal → choose inputs → Check → copy command → terminal → return and Check. The screenshot shows a large blocked form and five buttons, four unavailable. | Put verification on the successful build's summary. Replace the empty form with an actionable status. Auto-check on stable input selection and render one primary action for the current state. |

Primary implementation areas: [dashboard](../../scripts/tui.py), [runtime build and jobs](../../scripts/runtime_build_tui.py), [preparation jobs](../../scripts/preparation_tui.py), and [runtime trial handoff](../../scripts/runtime_trial_status.py).

## Target experience

Keep three workspaces: **Recipes**, **Instances**, and **Runtimes**. Give preparation and runtime builds one visible job entry each, in their own workspace. Keep shortcuts as accelerators. A selected item has a short summary, one primary action, and a few relevant secondary actions. For example, a recipe missing required files offers **Prepare**; a ready recipe offers **Configure launch**. **Readiness details** remains available. If readiness is unknown, say why and offer an appropriate check or recovery; do not treat a previous observation as authorization to start. Keep cleanup and removal secondary.

After a runtime build succeeds, keep the completed job selected and show the next action immediately. Use the same summary when reopening the job from history. **Verify with a recipe** opens the recipe choice and verification state in the job view, without a second full-screen modal. Preselect a sole compatible recipe; show the choice when there are several. Show the effective data root and offer **Change** without requiring input on the common path. Recheck read-only status after selection or return from preparation, verification, or adoption; keep **Refresh check** for explicit retry. Ignore late results after scope changes.

```text
Strata v0.2.30 · Image built · Not verified
Recipe: <selected recipe> ▾       Data root: ~/llm-recipes [Change]
Local prerequisites look ready. Verification still checks Docker and the GPU.
[Verify recipe]       Details · Logs
```

When the launcher has changed but the installation scope still matches, offer explicit verification of the recorded image. Show its image ID and the current launcher revision before confirmation. Require fresh smoke evidence before adoption.

```text
Strata v0.2.30 · Image built
Launcher installation changed. Fresh verification is required.
[Verify existing image]             Details · Logs
```

**Open build setup** carries forward known inputs, not approval. Do not promise that the older candidate is still selectable: looking up a latest-compatible candidate again can return a different release. Always show the resolved release before approval. Do not automatically reinstall, retry, or migrate an old job.

| Verification state | Primary action or message |
| --- | --- |
| Checking | **Checking local prerequisites…** with visible progress; no action runs yet. |
| Installation mismatch, busy scope, or inspection failure | Explain the specific blocker and show a relevant recovery action. Show technical paths, exact identities, and error text under **Details**. |
| Launcher changed within the same scope | **Verify existing image**. Confirm the same immutable image and the current launcher; run a fresh trial without rebuilding or reusing earlier smoke evidence. |
| No matching recipes after successful inspection | **No installed recipes use this runtime family.** Offer **Browse recipes**. If one recipe's configuration fails validation, show its reason instead of calling it a true empty state. |
| Required preparation is missing | **Review preparation** for the selected recipe and root, with a separate **Prepare** approval. Identify that this prepares the installed recipe, not the candidate. |
| Ready to verify / interrupted verification | **Verify recipe** / **Resume verification**. Review the scope, run the existing verifier, and stream its output. Keep the dashboard open until the operation exits. Use **Preparation…** to review missing inputs if a run fails. |
| Verified but not selected | **Use for this recipe** with an explicit explanation that it switches only that recipe's local runtime. Require **Confirm adoption** after displaying the scope. |
| Selected | Show **In use for this recipe** and the active runtime. Keep rollback separate. Never present stale verification evidence as current. |

## Delivery order

1. **Fix the misleading blocker.** Return explicit discovery outcomes instead of passing an error as an empty list. Show **Verification blocked** on the completed job for an installation mismatch; put **Open build setup** there and retain **Logs**. Treat missing installation, changed stamp, checkout/registry mismatch, true no-match, and inspection error as distinct outcomes. Cover the actual upgrade-after-build case first. Do not change the CLI guard or weaken what can be verified.
2. **Simplify verification in place.** Move the handoff onto the completed job view. Auto-select a sole result; auto-inspect on stable scope; show one next action and use the correct prepare/resume/adopt labels. Where possible, route to the existing preparation preview under the same recipe/root. Reuse the guarded CLI for in-dashboard verification and adoption instead of introducing a second trial executor. Fit the Runtimes editor, review, and Jobs controls into 80×24 and make controls reachable without horizontal scrolling at 60×20. Ship these two steps before redesigning the rest of the dashboard.
3. **Make daily flows visible.** Add contextual Recipes and Instances actions and a small footer for keys that work in the current view. Use **Enter** to open details or review, not to stop, delete, or adopt from a table. Use **Esc** to go back, restore focus by object ID, and expose `?` help. Keep existing keys where they work today; never intercept typing in editable fields. Clarify instance loading/empty/error states and improve logs. Give each job view one contextual entry and clear scope; retain operation-specific approval and recovery.
4. **Polish after observation.** Add a local recipe-name/model filter with no rerun of host probes; add job filters only if history warrants them. Verification stays attached to the dashboard until the verifier exits. Closing the dashboard during verification, durable cancellation, and uncertain Docker cleanup require a separate recovery design. Reusing an image already built against a different installation is a separate provenance design, not a workaround for this UI issue.

## UX references

- [Nielsen Norman Group: 10 usability heuristics](https://www.nngroup.com/articles/ten-usability-heuristics/): make status visible, let users recognize actions without memorizing shortcuts, and give errors a recovery path.
- [IBM Carbon: Empty states](https://carbondesignsystem.com/patterns/empty-states-pattern/): replace a failed or empty control with a message and action appropriate to the cause. Do not present a permissions or installation error as no results.
- [GOV.UK Design System: Button](https://design-system.service.gov.uk/components/button/): use one visually primary action per decision. Label it for what it actually does.
- [Command Line Interface Guidelines](https://clig.dev/) and [Lazygit keybindings](https://github.com/jesseduffield/lazygit/blob/master/docs/keybindings/Keybindings_en.md): show progress during long operations; make help available in the terminal. Make focus and status readable without relying on color alone.

## Acceptance and validation

- **CPU regression:** a successful v0.2.30-like job plus a newer installed snapshot and a populated catalog shows an installation blocker, never an empty picker or a verification/adoption command. A genuine no-match and a failed inspection show different recovery. Cover reinstallation with changed stamp, stale worker results, changed root or recipe, missing inputs, resume, and verified versus selected state.
- **Keyboard and layout:** test first-run Prepare → Start → Logs, successful build → verification action, historical blocked job → fresh review, empty/error views, and Cancel/Back at 80×24 and 60×20. Test quiet/error/ended logs, a user reading history while logs append, and focus after refresh and resize. Verify no preview, navigation, refresh, or job selection starts a mutation or contacts upstream implicitly.
- **Operator walkthroughs:** without docs or memorized shortcuts, find how to prepare and start a recipe, find verification from build completion and later from job history, and explain what happened to the blocked v0.2.30 job. The success signal for the blocked case is choosing a safe next step, not bypassing the check. Record wrong turns and points that require help.
- **Project checks:** use CPU-only Textual Pilot tests and fixtures. Update the [launcher guide](../launcher.md#terminal-dashboard) and regenerate the tracked screenshots for the affected views with `scripts/generate_tui_screenshots.py`. Run `bash scripts/check.sh` and obtain independent diff review for behavior changes. Verify real Docker/GPU preparation, smoke, adoption, and rollback separately on the target workstation when requested.
