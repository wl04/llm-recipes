# Launcher UI patterns

Choose by user task. The [terminal contract](../../architecture/terminal.md) defines behavior. Use the [visual checks](visual-acceptance.md) to verify what the operator can see and do.

## Compose the screen

| Task | Reuse | Keep specific to the task |
| --- | --- | --- |
| Browse a workspace (W01, B00) | [InventoryTable and Target](../../../src/llm_recipes/tui/components/inventory.py), [summary](../../../src/llm_recipes/tui/components/summary.py) | Distinguish empty, filtered, missing and unverified. Never select a replacement by name or position. |
| Choose a resource | [ResourcePicker](../../../src/llm_recipes/tui/components/picker.py) for an exact snapshot choice; [Runtimes](../../../src/llm_recipes/tui/workspaces/runtimes/build.py) for a release with live requirements (B01) | Selecting is not approval. Show the filter on request. |
| Review a decision (B02, B03) | [ScreenHeading](../../../src/llm_recipes/tui/components/frame.py), [requirements](../../../src/llm_recipes/tui/workspaces/runtimes/panels.py) | Keep target, effects, costs, access and first blocker visible before approval. Details are read-only. |
| Follow a build (B07, B08) | [Runtimes](../../../src/llm_recipes/tui/workspaces/runtimes/build.py) and [Jobs](../../../src/llm_recipes/tui/workspaces/jobs/progress.py) | Report measured progress only. Distinguish session ownership from job state. Keep the release selected when the build finishes. |
| Edit a path (X04N) | [StorageApp](../../../src/llm_recipes/tui/storage.py) field and preview | Only a demonstrably new store enters setup. A failed read (X04) requires recovery. |
| Protect a decision (X10, X10Q, X14) | [ResizeGuard](../../../src/llm_recipes/tui/navigation/dialogs.py) and [QuitDialog](../../../src/llm_recipes/tui/navigation/quit.py) | Measure actual effects and controls. Never expose a hidden confirmation or stack duplicate decisions. |

## Frame and emphasis

- Use `frame_margin` for the workspace and footer: 2 / 4 / 8 cells at 80 / 120 / 160 columns. Use one active workspace strip. `WorkspaceStrip` on a covered route conveys context only.
- Keep the target and state together above borderless panels. Stack related panels at 80 columns. Where two columns help at 120 and 160, align the headings and leave a three-cell gutter. Scroll the body, not the actions. Preserve identity when values wrap.
- Use [theme roles](../../../src/llm_recipes/tui/appearance.py) and [shared styles](../../../src/llm_recipes/tui/styles/shell.tcss). Use `panel` for grouped content, `secondary` for captions, `launcher-muted` for labels, `warning` for risks and `error` for failures. State the consequence in words. Never infer severity from color alone.
- Distinguish selection, recommendation and focus. Use `launcher-selected` for selection, `accent` for the recommended action and `primary` for focus with their contrasting foregrounds. In monochrome, use explicit state text, bold recommendation and reverse focus. No active underline or `>` marker.
- Use the shared input colors for paths, names, filters and settings. Show italic hints in muted text at rest and in the same contrasting ink as typed text on focus. Underline the blinking caret and use the bar background with normal text color to distinguish it from both the field and the selection. Invert the focus colors for selected text.
- On storage entry, preserve the caret and manual selection. Disable automatic selection and focus tint. Inspect the painted field and selected text, not just the input rectangle.

## Vertical rhythm

Use `roomy_rows` for independent facts, steps and short lists. At **120 columns and 30 rows or more**, leave one empty row between items. Otherwise use consecutive rows, including at 160×24. Choose the column layout separately. Below 80×24, use the resize guard.

- Leave one empty row after panel headings and between stacked panels. Align the first items in comparable panels. Keep wrapped lines and continuations together. Leave space below the last item when it fits.
- Remove gaps before hiding content. Space saved profiles only if all rows fit. Keep long inventories, multi-line release identities, logs and dense technical output compact. Keep progress spacing stable as jobs update.
- First-use actions have fixed menu separators. Short confirmations can retain gaps when consequences and controls fit. Measure the actual content before offering approval.

## Actions and return

- Declare actions in the [registry](../../../src/llm_recipes/tui/navigation/registry.py). Use [ActionBar](../../../src/llm_recipes/tui/components/bar.py) for status, placement and overflow. Render enabled shortcut keys bold and colored, ordinary labels normal. Spell out Ctrl, Alt and Shift. Show Enter only for its actual target.
- Click a tab or use Left/Right from the tab strip or a workspace list. Focus the destination list so Up/Down selects a row immediately. Tab follows reading order. Keep the selected identity visible after focus moves. Esc cancels a filter edit, not the underlying draft. Do not act on hidden rows.
- Ctrl+O opens More. Execute the same checked action from its shortcut or full pointer target. Explain disabled actions on focus and pointer inspection. Ctrl+P opens read-only Help. Outside text entry, `?` also opens Help. Restore the initiating control on return.
- Focus Back, Stay or Keep running initially. Preserve edits, caret, selection, checked items and scroll across overlays and resize. Ignore stale reads. Below 80×24 use one guard; prioritize `Resize to 80×24` when only one line fits. Below 40×12 or when effects do not fit, block confirmation. Revalidate on return without replaying input.
- Back protects the current draft (X11). Quit describes all affected drafts and continuing or uncertain work. Recheck before exit. A launcher-owned worker blocks exit until it leaves. Quit never saves, stops or cancels. A cancellation request is not a confirmed outcome.
- Require a fresh decision on material change, even a lower cost. Recheck the exact revision and launch resources. Never substitute a port, image or device. Keep receipt-bound actions unavailable until the matching evidence exists. A lost reply calls for a submission check, not a retry. Never move focus to a new action on completion.
