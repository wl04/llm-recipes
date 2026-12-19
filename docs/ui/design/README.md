# Proposal C · launcher design preview

From the repository root, run this command with Python 3.14:

```sh
python3.14 -m scripts.ui_preview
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

## Review scope

Both MVP journeys require the redesigned interface: complete a coding task with a local agent and run BetterBench on the same service. The matrix distinguishes application capabilities from proposed controls. A feature on the MVP route can also contain optional enhancements. For example, typed paths suffice for import; a native browser can wait.

Proposal C is the implementation baseline for #43. **Illustrated** and **Partial** describe example coverage, not approval gates. The manifest uses `Review` and `Hold` for these coverage values. Implement unpictured states with the shared controls and test their behavior in the working launcher. Keep the pinned screen IDs and design revision in each assignment. The audited source revision identifies existing behavior, not the design revision.

For the [shared foundation review](foundation.md), open `index.html?foundation`. The four sections follow the Foundation rows and their screen order in the matrix. The full gallery remains available from **All screens**.

## Textual acceptance plan

Use the [visual acceptance gate](visual-acceptance.md) to compare production captures with the Proposal C references and approve material deviations.

Use three reference layouts for Proposal C. Run the primary keyboard and pointer journeys at 80×24 and 120×30. Check wide layouts at 160×45. Keep dark, light and monochrome coverage. Intermediate sizes must reflow without a separate test suite for each one.

The foundation task aligns the [terminal acceptance matrix](../../architecture/terminal.md#acceptance-matrix) and [shared Textual test sizes](../../../tests/tui/shell/test_shell.py). Keep focused checks for crossing the minimum width and height. The resize guard must block covered input and restore the draft and focus without replaying an action.

## Edit the preview

- [Screens](screens.toml): each `[Journey.ID]` has a stable ID and one or two panels. Use `related` to link alternatives. Mark one focused row with `focus = true` or one focused action with `^`. Separate actions with `|`. Prefix at most one recommended action with `!`. Focus and recommendation are independent. Use `overlay = true` for a covered workspace with its own action row and no workspace shortcuts.
- [Feature matrix](matrix.toml): separate `current`, `mvp` and `post_mvp`. Assign every screen to at least one feature in `pins`. Each registered action has one audit owner. Use `missing` for gaps in the earliest applicable phase. Later enhancements must not block the MVP design.
- [Roadmap](roadmap.toml): include each required feature in the applicable MVP steps. Assign each feature to its first delivery phase: Foundation, MVP or Post-MVP. Shared screens take the earliest scope of their linked features.
- [Generator](../../../scripts/ui_preview/__init__.py) and [gallery template](../../../scripts/ui_preview/templates/viewer.html): keep the preview independent of the installed launcher. The [dashboard screenshot](../screens/dashboard.svg) shows the production UI.

Run `.venv-launcher/bin/python -m pytest tests/test_ui_preview.py` to check offline links, design references, focus, exports and the 80×24, 120×30 and 160×45 grids. These checks do not validate the production TUI or hardware.
