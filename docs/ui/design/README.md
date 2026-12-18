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
| `matrix.html`, `matrix.json` | Review capabilities, design gaps, evidence links and the manifest with file hashes. |
| `roadmap.html` | Review the proposed MVP journeys and delivery order. |

Add `--export` to the same command to render `overview.png` with `google-chrome` in a temporary browser profile. The screenshot depends on local fonts and Chrome. It is not part of the reproducible file hashes.

## Review scope

Both MVP journeys require the redesigned interface: complete a coding task with a local agent and run BetterBench on the same service. The matrix distinguishes application capabilities from proposed controls. A feature on the MVP route can also contain optional enhancements. For example, typed paths suffice for import; a native browser can wait.

Review scope first, then the screens for each essential workflow, then delivery order. **Review** means the row is ready for discussion. **Hold** lists missing designs or decisions. Neither authorizes implementation. Cite a screen such as `index.html#L01-120-dark` and the packet ID in `matrix.html`. For implementation, pin the approved repository commit as well. The audited source revision identifies existing behavior, not approval of the design.

## Edit the preview

- [Screens](screens.toml): each `[Journey.ID]` has a stable ID and one or two panels. Use `related` to link alternatives. Mark one focused row with `focus = true` or one focused action with `^`. Separate actions with `|`. Prefix at most one recommended action with `!`. Focus and recommendation are independent.
- [Feature matrix](matrix.toml): separate `current`, `mvp` and `post_mvp`. Assign every screen to at least one feature in `pins`. Each registered action has one audit owner. Use `missing` for gaps in the earliest applicable phase. Later enhancements must not block the MVP design.
- [Roadmap](roadmap.toml): include each required feature in the applicable MVP steps. Assign each feature to its first delivery phase: Foundation, MVP or Post-MVP. Shared screens take the earliest scope of their linked features.
- [Generator](../../../scripts/ui_preview/__init__.py) and [gallery template](../../../scripts/ui_preview/templates/viewer.html): keep the preview independent of the installed launcher. The [dashboard screenshot](../screens/dashboard.svg) shows the production UI.

Run `.venv-launcher/bin/python -m pytest tests/test_ui_preview.py` to check offline links, design references, focus, exports and the 80×24, 120×30 and 160×45 grids. These checks do not validate the production TUI or hardware.
