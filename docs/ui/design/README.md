# Launcher UI

## Implement one state

1. **Trace the journey.** Start with the issue and the [terminal contract](../../architecture/terminal.md). Check the generated [navigation](../navigation.md) and [actions](../actions.md), then follow the route into the mounted screen and its tests. Identify the target, effects, first blocker, safe exit and return state.
2. **Choose the presentation.** Use the [launcher patterns](foundation.md). Find the state in the [journey matrix](matrix.toml) and [screen references](screens.toml). If no frame applies, name the shared patterns and observable differences. Do not build a second UI to illustrate the state.
3. **Test first.** Use an isolated production-shaped fixture. Reproduce the gap in a focused test. Verify the initial viewport, keyboard and pointer effects, refusal and recovery. Test shared behavior at its owner, not in every journey.
4. **Compose the screen.** Keep policy in the service or action declaration. Use the existing components and styles. Change a shared rule only when the same requirement applies to its other consumers.
5. **Verify.** Inspect mounted output using [visual acceptance](visual-acceptance.md). Run the [applicable checks](../../project-instructions.md#checks). Pair the evidence with the reference and get independent review. Ask the maintainer to resolve material differences before acceptance.

### Example: blocked Quit (X14)

Start with the running worker in [Jobs recovery](../../../tests/tui/jobs/test_recovery.py). Request Quit while the worker belongs to this launcher. Check that the visible refusal identifies the operation, explains how to return and focuses Back. There must be no exit target, even after a cancellation request. Finish the worker and require a fresh Quit request. Exercise the compact guard separately. Use the [existing Quit decision](../../../src/llm_recipes/tui/navigation/quit.py), not a second confirmation stack.

## Reference scope

[#43](https://github.com/wl04/llm-recipes/issues/43) and its child issues own delivery order and acceptance. The matrix maps intent to examples and proof. **Illustrated** and **Partial** (`Review` and `Hold` in the manifest) describe illustration coverage, not implementation status. For example, a missing storage recovery frame is not evidence of missing recovery behavior. A native file browser is optional; typed import is not.

Proposal C is the independent design baseline for #43, pinned at `901394a000f61095bce5141046cb04d41f490694`. Preserve its IDs and provenance. The matrix's `source` pins historical code and test links, not the design revision. Use the current registry and named tests rather than maintaining a parallel list of actions or line numbers.

## Optional offline preview

For a full reference review, run this command from the repository root:

```sh
.venv-launcher/bin/python -m scripts.ui_preview
```

Open the printed `file:` URL. The generator uses the standard library. The preview uses synthetic data and needs no server, installation, Docker, model files or GPU. Only the optional links to GitHub need a network connection.

The command writes these files to `dist/ui-preview/`. Keep the directory together for local links. Do not commit it.

| File | Purpose |
| --- | --- |
| `index.html` | Browse screens by journey, size and theme. Use the arrow keys or the selector. |
| `launch.html` | Simulate configuration, preparation, launch and stop. **Demo hardware** changes the available GPUs. |
| `overview.html`, `frames.txt` | Inspect the six-screen overview or all terminal grids without JavaScript. |
| `contracts.json` | Inspect terminal dimensions, panel rectangles and semantic spans by gallery frame ID. See [visual acceptance](visual-acceptance.md). |
| `matrix.html`, `matrix.json` | Review capabilities, design gaps, evidence links and the manifest with file hashes. |
| `roadmap.html` | Review the proposed MVP journeys and delivery order. |

Add `--export` to the same command to render `overview.png` with `google-chrome` in a temporary browser profile. The screenshot depends on local fonts and Chrome. It is not part of the reproducible file hashes.

Open `index.html?foundation` for just the shared examples. The gallery follows matrix order and includes each shared screen once.

## Edit the preview

- [Screens](screens.toml): each `[Journey.ID]` has a stable ID and one or two panels. Use `related` to link alternatives. Mark one focused row with `focus = true` or one focused action with `^`. Separate actions with `|`. Prefix at most one recommended action with `!`. Focus and recommendation are independent. Use `overlay = true` for a covered workspace with its own action row and no workspace shortcuts.
- [Feature matrix](matrix.toml): separate `mvp` from `post_mvp`. Assign every screen to at least one feature in `pins`. Use `missing` for illustration gaps in the earliest applicable phase and `proof` for observable outcomes. Do not refresh the historical audit fields to track implementation.
- [Roadmap](roadmap.toml): include each required feature in the applicable MVP steps. Assign each feature to its first delivery phase: Foundation, MVP or Post-MVP. Shared screens take the earliest scope of their linked features.
- [Generator](../../../scripts/ui_preview/__init__.py) and [gallery template](../../../scripts/ui_preview/templates/viewer.html): keep the preview independent of the installed launcher. The [dashboard screenshot](../screens/dashboard.svg) shows the production UI.

Run `.venv-launcher/bin/python -m pytest tests/test_ui_preview.py` to check offline links, design references, focus, exports and the 80×24, 120×30 and 160×45 grids. These checks do not validate the production TUI or hardware.
