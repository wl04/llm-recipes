# Launcher visual acceptance

Treat a material visual deviation as an acceptance blocker until it is fixed or the maintainer approves it. Compare the production Textual screen to the applicable reference. Review equivalent information hierarchy and interaction, not pixel equality between a terminal and a browser.

## Evidence and criteria

1. Name the screen ID, design revision, production commit, fixture state, terminal size and theme. Use isolated CPU fixtures. For a state without a frame, name the shared patterns it must follow. Do not use the unreadable-store reference (X04) for a verified empty store.
2. Pair actual Textual captures with the reference at 80×24 and 120×30. Check the 160×45 reflow. Compare groupings, density, target and state, the first blocker, and primary and safe exit actions. Decision-critical facts must be visible before approval without scrolling. Put technical evidence behind explicit Details. Check focus, hit targets, and the distinction between Back, Quit and cancellation.
3. Check dark and light against the [reference palette](../../../scripts/ui_preview/templates/terminal.css). Track surfaces, text, selected rows, focus, primary actions and state colors by semantic role. Record expected and observed values for material palette deviations. If the maintainer approves a terminal-specific substitute, record the approval with the affected expectation. In monochrome, verify that text and focus cues convey state and priority without color. `NO_COLOR` SVGs show simulated cue evidence only. They use truecolor export and do not establish the palette of a monochrome terminal.
4. Require independent review for a material change to layout, emphasis or palette. Record approved deviations with their screen ID and reason. Do not change the reference or accept a production snapshot merely to make a check pass.

## Reproduce a paired comparison

From a clean checkout with the locked development environment, run:

```sh
.venv-launcher/bin/python -m tests.tui.reviews.visual_report
```

Open `dist/proposal-c/index.html` offline. Choose a screen, width and theme. The left side uses the [gallery renderer](../../../scripts/ui_preview/layout.py); the right side shows the mounted Textual SVG with local fonts and no window decoration. Inspect `dist/proposal-c/comparison.json` for the revision, fixture, reference hash, expected and observed geometry, and differences. Keep the patch with any evidence marked as local edits. Do not commit the report.

The command rejects failed launcher checks and incomplete evidence. `expected` and `gaps` compare against the unmodified references. `launcher_expected` and `launcher_gaps` use [fixture-specific launcher expectations](../../../tests/tui/reviews/launcher_contract.py). Both compare the same `observed` cells. Use `--strict` to also fail on raw differences, including intentional ones. Do not use the raw count as a release target.

The matrix covers W01, B00, B01, B02, B03, B07, B08, X12C, X12, X13 and X04N at all three sizes in dark, light and simulated monochrome. X04N is the launcher-owned supplemental reference for a new store, not part of the pinned Proposal C revision.

B02 compares the initial decision with focus on the release list. Expand **Optional keyboard focus on Build** to inspect the same decision with the button focused. Neither capture submits work. B01 filters for `rad` and uses the available packaged release, not an invented second match. W01 uses synthetic profile rows and real action availability checks. The header and action checks compare normalized fixture labels, not arbitrary substrings.

For [Profiles](https://github.com/wl04/llm-recipes/issues/144), B00 defaults to **Enter Create a profile** and names the highlighted task. W01 fills the available height. At 120 columns and above, keep the selected profile beside its decision; stack the panes below that width. Check the revision, model, release, device and one named next action. Inspect **Prepare**, **Start**, both queued states and **Connect** at 80×24, 120×30, 160×45 and 216×56 in all three modes with `tests/tui/profiles/test_workspace.py`. The row and pane must agree. Do not show an approval during progress or a usable endpoint before a matching ready observation. P01 uses the release list and **Use this runtime**. Compare these mounted states to the historical references without changing the reference captures.

The [preview generator](README.md) exports `contracts.json` from the rendered grid. Coordinates start at zero. A panel is `[column, row, width, height]`; each semantic span is `[column, row, width, text]`. The mounted probe reads painted text and computed styles, not declared CSS or widget existence. It measures connected surface runs, not widget bounds. A color mismatch can also cause a missing surface or role.

- Compare panel counts and rectangles, heading positions and badge alignment with a one-cell tolerance. Check the navigation and action strips and the hint row at their exact rows. Check the current tab, focus and primary emphasis separately.
- In monochrome, inspect the text rows and non-color cues, not palette or panel colors. A highlighted cell is not proof of keyboard focus. Keep the interaction checks.
- Review meaning, label/value alignment, spacing, clipping and interaction manually alongside the measured differences. Never restore obsolete shortcuts, invent measurements, or move focus from Back to approval to match a frame. Keep these differences visible in review.
- Check [vertical rhythm](foundation.md#vertical-rhythm) on painted rows. Resize through 120×29 and 120×30 without changing selection. Check 160×24 separately from 160×45. Verify wrapped facts, the last visible item, focus, scrolling and pointer targets. A matching panel rectangle does not verify the rows inside it.
- Use shared layout components. A continuous centered dialog is not equivalent to a workspace with separate panels. Check the mounted geometry before changing selectors or adding overrides.

## Automated checks

- **Shared controls:** test [launcher patterns](foundation.md) at their owner. Check painted styles, focus versus recommendation, manual selection, disabled cues, action placement and responsive geometry.
- **Screen behavior:** use production-shaped IDs, paths, unknowns and long values. Check consequences in the initial viewport, action labels, hit targets, covered controls, refusal and return. Test both safe entry and deliberate navigation to approval.
- **Mounted conformance:** `layout` requires [the mounted audit](../../../tests/tui/reviews/test_proposal_c.py) across all 11 paired fixtures. The [guard checks](../../../tests/tui/shell/test_quit_guards.py) exercise X10Q and X14 separately at actual guard sizes. Check warning and error guidance against the reference palette with at most one RGB step per channel for terminal rounding. Compare sampled button fills, disabled text and warning headings exactly.
- **Production drift:** `layout` also runs `scripts.generate_screenshots --check` against the documentation SVGs. This detects change, not design compliance.
- **Human review:** inspect actual captures for hierarchy, line breaks, legibility and balance. The [comparator](../../../tests/tui/reviews/visual.py) checks bar and hint labels after whitespace normalization, not every character’s color or placement. Zero reported gaps is not acceptance.

Keep the raw report separate from the adapted assertions. For each discrepancy record the state, expected and observed result, and disposition: defect, truthful fixture difference, terminal adaptation, measurement limitation or separate enhancement. Link any approval to the affected expectation. Resolve unexplained differences before acceptance.

Run the mounted audit directly to keep the SVGs and frame metadata for review:

```sh
.venv-launcher/bin/python -m pytest -q -rP tests/tui/reviews/test_proposal_c.py
```

Pair the captures with the gallery built from Proposal C revision `901394a000f61095bce5141046cb04d41f490694`. Use each case's `manifest.json` to match its SVGs to the gallery frames. Record the production commit with the evidence, or the base commit and patch if the worktree has uncommitted changes.

Run `.venv-launcher/bin/python -m pytest -q tests/tui/shell/test_quit_guards.py` for the separate mounted guard captures. Inspect `X10Q-*.svg` and `X14-*.svg` in that run’s pytest temporary directory. These captures use actual guard dimensions, not the paired matrix dimensions.

Run `.venv-launcher/bin/python -m pytest -q tests/tui/instances/test_frames.py` for W04, W04E, L05, L05C, L06–L09A and N00. Each size and theme case exports the mounted SVGs by screen ID in its pytest temporary directory. The fixture uses a simulated launch, inference response, Pi binding and confirmed Stop. Compare the N00 focus marker and the Stop reservation warning to their paired references. Use the same directory to inspect the initial Back focus in Connect and in the approval screens.

### Inline import choices and progress (I05, I05M, I07, I09)

Run the [import audit](../../../tests/tui/models/test_import_frames.py) in the locked development environment. Record the production revision and any local patch with the evidence:

```sh
git rev-parse HEAD
git status --short
evidence=$(mktemp -d)
.venv-launcher/bin/python -m pytest -q tests/tui/models/test_import_frames.py \
  --basetemp "$evidence/pytest"
printf 'Import evidence: %s\n' "$evidence/pytest"
```

The audit covers 80×24, 120×30, 160×45 and 216×56 in dark, light and simulated `NO_COLOR`. It selects Move for two synthetic GGUF shards from separate source directories, checks the listed originals and switches to Copy without moving files. Enter from the name field focuses **Copy model**. A second Enter submits once. The CPU worker pauses after reporting the first 64 bytes of shard 2. I07 shows inline progress. I09 shows the same operation after opening **View job** and returning with Esc. The audit also dismisses **Cancel job…** through **More** and `c` with **Keep running**, then verifies that Back leaves the worker running.

In each pytest case directory, open `I05.html`, `I05M.html`, `I07.html` and `I09.html` offline for the paired views. The matching `.svg` is the raw mounted capture, `.proposal.txt` is the reference grid and `.json` contains the comparison. Use `focus` for the actual control and painted cue, `hit_targets` for zero-based regions and center hits, and `clipping` for missing facts and viewport scroll. `overflow` lists commands reachable through **More**. `palette_ink_fill` records expected and painted foreground/background at selected cells in dark and light; it is empty in `NO_COLOR`. Check the paired captures for wrapping and emphasis that these probes do not measure.

At 216×56 inspect the mounted SVG and JSON files, including `Done`. There is no pinned reference at this size. Check that the centered form stays within 94 content columns and the panel background ends below the content, not at the footer. Compare the title, model name and transfer facts across states. The working surface must not split at the method descriptions. Verify that **Enter Done** returns to the refreshed inventory.

The import audit pins the four reference frames at `901394a000f61095bce5141046cb04d41f490694`. To derive the digest, load `docs/ui/design/screens.toml` and `scripts/ui_preview/templates/terminal.css` from that commit with `git show`. With the gallery renderer, concatenate the CSS, then each frame's HTML and plain text in `I05`, `I05M`, `I07`, `I09` order and ascending size within each frame. Hash the UTF-8 bytes with SHA-256. The audit verifies the current inputs against that digest before using the references. It does not require Git history in CI or rewrite the references.

Read `deviations` alongside the paired views. The reference’s Atlas paths, free space, byte counts and IDs are illustrative; the audit uses isolated paths and observed values. Job IDs, elapsed time and available space vary between runs.

- **I05:** Keep the editable name, source, size, destination, methods and effects in one pane. Show the typed path only in its input. Use Home and End to inspect long entries. Esc restores the path field, as does a refused submission. Align each method with its effect on one row. The selection marker and keyboard focus have distinct cues. Enter on a selected safe method runs its named action. Exact paths and free space belong in **Details**.
- **I05M:** Selecting Move does not focus or activate **Move model**. Enter on Move focuses the named confirmation. Show the original directories and filenames in full. `␠` marks a space in a Move source so line wrapping cannot hide it. Withhold confirmation if the effects do not fit.
- **I07 and I09:** Keep progress in the import pane. Keep the same heading, name, size and destination. Derive the Copy bar and percentage from measured bytes and the known positive total. Do not estimate unknown progress. The receipt ID, destination path and step history belong in the optional Job view. Back does not cancel. Keep the return focus on **View job**.

Do not commit captures.

## Screen expectations

For B02 and B03, use the exact pinned base and local storage observations from the same preview. The uncached Radiance fixture has 460,016,955 compressed layer bytes and no verified storage paths. Check that the summary distinguishes the base download from the peak allowance and that Details records both. In the capacity fixture, check shared, low and separate free space at 80×24 without moving the approval off screen.

**W01 and B00:** Use **Library** when the fixture has no store alias. Keep the device panel below the first-use choices. After a standalone model import or runtime registration, keep the same GPU, memory, storage and warning layout. Keep setup guidance in the choices, not in **This device**. Focus **Create a profile** until the operator selects another task or saves a profile. Do not invent hardware, storage or running state. At 80×24, W01 and B08 keep their commands and expose Help through **More**, `?` and `Ctrl+P`. At wider sizes, verify the visible Help action too.

**P02, P08 and P09 (New profile and Edit):** At 120 columns or more, both panels fill the available height with a three-cell gap. This intentional difference from the 11-row reference gives launch warnings and estimates the remaining rows below the settings. Below 120 columns, stack the panels. Apply [vertical rhythm](foundation.md#vertical-rhythm) to independent fields, including **More settings**. Keep context limits next to the input. Check the focused field, caret and resource choices across resizes.

**X04N:** The badge is not a panel caption. Color focus includes the input padding; monochrome reverse video covers only the editable span. Keep both two-cell gutters neutral in monochrome. A contrasting caret inside the focus fill does not split the field. Check manual selection and the disabled Initialize action after a failed preview.

**B01 and B02 approved deviations:** At 120 columns or more, show the exact release inventory on the left and build requirements on the right. Use equal-height panels with a three-cell gap. Align the release column headings and the selected release heading. Keep both panels full height during progress and completion. Below 120 columns, stack the requirements below the list and give the inventory the remaining height. Align the panels with the workspace margins. Keep the tabs and footer full width. Focus the release list. A row click or arrow selects without building. `/` reveals the filter. Enter in the filter returns to the list. B01 has one available Radiance match for `rad`; B02 has all three packaged choices.

Show the selected release above download, disk allowance, Docker access and a short description of the effects. Keep technical identifiers in Details unless a discriminator is needed to distinguish releases. `Enter Build <version>` acts only on a fully visible decision for the highlighted release. Preserve a readable exact target even if the list scrolls. Use reverse video for monochrome focus and bold for the unfocused primary action. Resize checks include 216×56 in addition to the reference sizes.

**B03 approved deviation:** Show read-only details in the same pane. Keep both exact digests inspectable, with the reviewed platform, daemon, byte counts and fixed Docker build flags. The worker resolves the context path and build labels. Scroll for warnings and the full review. Do not offer Build in Details. **Hide details** or **Back** restores the release list without submitting.

**B07 and B08 approved deviations:** Keep the release list visible and the exact target selected while a separate CPU fixture holds the pinned download and completes the same job. Show measured step counts, elapsed time when available and unknown transfer size when unmeasured. Distinguish a detached worker from a launcher-owned job. Do not show session controls. Keep `j` **View job** optional and offer **More → Cancel job…** for eligible jobs. On success, show **Built** on the matching row and keep `i` **View installation** optional. Never open the installation or Jobs automatically.

| Reference | Mounted evidence |
| --- | --- |
| W01, B00, B01, B02, B03, B07, B08 | Saved profiles and an uncached packaged build on an empty initialized store. The audit exports captures at each size and theme. B02 checks the painted palette, and B03 checks exact digests and read-only controls. |
| X12C, X12, X13 | Quit with no pending work, a running job, or both a job and unsaved profile edits. Show that Quit does not cancel work. Do not promise that a running job will continue. Stay has initial focus. Esc restores the draft and its field. |
| B07, X14 | [Jobs recovery](../../../tests/tui/jobs/test_recovery.py) checks the running download, operation and job identity, and Back-only refusal after leaving progress or requesting cancellation. Restoring the terminal must not turn a refusal into approval. Require a fresh Quit request. |
| B08 | Check the selected Built row, in-place result and optional inspection of the receipt-bound image. |
| X04N (Launcher) | The audit mounts the normal chooser with a simulated new path. The storage preview test also exercises an isolated uninitialized location. X04 covers a failed read only. |
| X10Q and edits alone | [Profile tests](../../../tests/tui/profiles/test_editor.py) exercise combined effects behind the guard and edits alone. [Resize tests](../../../tests/tui/shell/test_resize.py) check that all consequences are visible when confirmation reappears after a resize. Back keeps the edits and returns to the guard. |

A passing automated check is not visual approval. Keep any approved deviations with the paired evidence and review the affected production captures before regenerating the documentation screenshots.

[#80](https://github.com/wl04/llm-recipes/issues/80) owns visual catch-up for the already shipped shared screens, including the data-store chooser and Quit. The #43 integration lead owns the shared-screen checkpoint before the remaining MVP implementation resumes. Track storage and Quit separately from workspace styling. Before accepting [#43](https://github.com/wl04/llm-recipes/issues/43), the integration lead repeats the gate for both MVP journeys as integrated flows.
