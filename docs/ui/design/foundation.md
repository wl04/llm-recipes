# Shared launcher controls · Proposal C

Open **Shared foundation** in the gallery. Use the four section buttons to jump between decisions, or the arrows to follow each example. A screen shared by several features appears once, under its first feature. **All screens** keeps the current size, theme and example. These are static designs for review, not production controls.

## Five workspaces

- **W01 / W01A / L00.** Click a workspace tab, or focus the tab strip and use Left or Right. Arrows select in the list. Tab and Shift+Tab move focus in reading order. Enter acts on focus, not on the filled recommendation. When focus leaves a row, mark its identity **Selected**. A click on a row selects it; a labeled action opens its destination.
- **W01F → W01Z.** Keep the filter with its workspace. Esc discards only the filter edit. Clearing and applying restores the prior selection if it still exists. Never act on a hidden row.
- **W01R / W01E.** A missing target leaves no selection. A failed read keeps a visibly unverified snapshot, with target actions disabled. Ignore late reads for another view, store, target, draft or refresh. Never select a replacement by name or position.
- **W02–W05, W04E, B00, X04.** Keep one workspace strip and one lower bar. An empty workspace can still have related resources. Offer setup only for verified empty storage. A failed store read offers recovery, not initialization.

## Resize, refresh and exit

- **I03 → X10 → I03.** At 80×24 stack the list and detail. At 120×30 and 160×45 use two panes where useful. Keep the header and lower bar fixed; scroll the body. Reflow between sizes without losing focus, the selected ID, checked items, draft, caret or scroll position.
- **X10 / X10Q.** Below 80 columns or 24 rows, one guard covers the view. Show the actual dimensions and which dimension to increase. If only one line fits, prioritize `Resize to 80×24`. Allow a separate quit decision only if its effects and controls fit and the terminal is at least 40×12. Revalidate on return. Never replay input or stack confirmations.
- **P04 → X11.** Back protects just the changed draft. Keep editing restores the field. Discard returns to the origin without changing saved data.
- **X12C / X12 / X13 / X14.** Quit is distinct from Back, Stop and Cancel. Name any lost edits and continuing work. If the job read fails, say that detached work may continue. Recheck on confirmation. An in-session worker blocks exit until it actually leaves, even after cancellation is requested.

## Actions, More and Help

- **W01M / W01H.** Use one status line: blocker first, then progress, then the relevant outcome. Below it keep Back or Close, the primary action, frequent commands, More and Help in that order. Roots omit Back. Move lower-priority commands into More before clipping any label. Never activate an incomplete confirmation.
- **I03 / I04 / X02.** While editing, printable keys enter text, including `?`. Ctrl+P opens read-only Help. Elsewhere `?` also works. Ctrl+O opens More. Closing either restores the exact initiating control. Covered actions cannot receive input.
- **N00 / X01 / X01D.** More runs the same checked commands as their shortcuts. Make the entire labeled target clickable. Explain unavailable commands on focus and pointer inspection. Neither Enter nor a click can run one.
- **B07 → X01 → X08 → X06 → X09.** Put each action in the bar or More, not both. In this build, More opens the cancellation decision with focus on Keep running. A request is not a result. Preserve completed effects and show only confirmed outcomes.

## Review and progress

- **B02 → B03 / B12 → B12A.** Show effects and costs before approval. Details are read-only. A material change expires the decision, even when the plan gets cheaper. Require fresh input for the revised target. Destructive decisions start on the safe exit.
- **I05 → I05P → I06 → I07.** Submit once for the reviewed identity and revision. Suppress repeated keys and clicks. Do not offer View job until the matching receipt and detail exist. Keep focus on Back when a receipt arrives. Show measured bytes separately from steps. Use elapsed time and a named stage when totals are unknown, as in B07.
- **I08 → I09 / I10.** Back restores the actual origin. Neither background progress nor completion moves focus to a new command. A lost reply leads to I12 and a check by store and submission ID, never a second submission. I13 requires a matching receipt.
- **L01 / L01D / L10.** Check the saved revision and exact launch resources again at approval. A conflict blocks Start. Do not change the port, image or device to make a stale review pass.

The [feature matrix](matrix.toml) defines screen references and acceptance checks. For states without a mockup, apply these patterns and test the working interaction. Ask before changing the scope, service contract or approval boundary.
