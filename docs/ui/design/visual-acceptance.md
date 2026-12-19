# Proposal C visual acceptance

Treat a material visual deviation as an acceptance blocker until it is fixed or the maintainer approves it. Compare the production Textual screen to the applicable Proposal C reference. Review equivalent information hierarchy and interaction, not pixel equality between a terminal and a browser.

## Evidence and criteria

1. Name the Proposal C screen ID, design revision, production commit, fixture state, terminal size and theme. Use isolated CPU fixtures. For a state without a frame, such as the normal data-store chooser, name the shared patterns it must follow. Do not use the unreadable-store reference (X04) for a verified empty store.
2. Pair actual Textual captures with the reference at 80×24 and 120×30. Check the 160×45 reflow. Compare groupings, density, target and state, the first blocker, and primary and safe exit actions. Decision-critical facts must be visible before approval without scrolling. Put technical evidence behind explicit Details. Check focus, hit targets, and the distinction between Back, Quit and cancellation.
3. Check dark and light against the [reference palette](../../../scripts/ui_preview/templates/terminal.css). Track surfaces, text, selected rows, focus, primary actions and state colors by semantic role. Record expected and observed values for material palette deviations. If the maintainer approves a terminal-specific substitute, record the approval with the affected expectation. In monochrome, verify that text and focus cues convey state and priority without color. `NO_COLOR` SVGs show simulated cue evidence only. They use truecolor export and do not establish the palette of a monochrome terminal.
4. Require independent review for a material change to layout, emphasis or palette. Record approved deviations with their screen ID and reason. Do not change the reference or accept a production snapshot merely to make a check pass.

## Automated checks

The `layout` lane captures actual Textual states and protects layout and behavior. Its documentation screenshot drift check compares against production captures, not the browser proposal. Keep conformance checks separate from drift checks. Use visible terminal content, measured geometry and rendered styles for conformance; do not use a browser-to-terminal pixel diff.

The `layout` lane requires the mounted Proposal C audit. Run it directly to keep the SVGs and frame metadata for review:

```sh
.venv-launcher/bin/python -m pytest -q -rP tests/tui/reviews/test_proposal_c.py
```

Pair the captures with the gallery built from Proposal C revision `901394a000f61095bce5141046cb04d41f490694`. Use each case's `manifest.json` to match its SVGs to the gallery frames. Record the production commit with the evidence, or the base commit and patch if the worktree has uncommitted changes.

The build review uses only recorded facts. It reports Docker free space as unknown when the plan does not measure it.

**B03 approved deviation:** Details shows the reviewed platform, daemon, byte counts and fixed Docker build flags. It does not show the literal context path or full command line. The worker resolves the path and build labels; the review does not present them as approved inputs.

| Reference | Mounted evidence |
| --- | --- |
| W01, B00, B01, B02, B03, X12C | Saved profiles and an uncached packaged build on an empty initialized store. The audit exports captures at each size and theme. B02 checks the painted palette, and B03 checks exact digests and read-only controls. |
| B07, X14 | The job recovery test captures a running pinned-base download and Quit refusal. It checks the current stage, unknown transfer size, elapsed time, and Back. |
| B08 | The runtime receipt test captures a completed build. It checks Back focus, the installation action and revalidation of the receipt-bound image. |
| Normal data-store chooser | The storage preview test captures an uninitialized location. Compare with the shared form and lower-bar patterns, not X04. |
| X12, X13, X10Q | Quit interaction tests capture a known detached job and the combined effects of unsaved edits and detached work, with and without the resize guard. Other tests cover uncertain work and refusal when effects do not fit. |

A passing automated check is not visual approval. Keep any approved deviations with the paired evidence and review the affected production captures before regenerating the documentation screenshots.

[#80](https://github.com/wl04/llm-recipes/issues/80) owns visual catch-up for the already shipped shared screens, including the data-store chooser and Quit. The #43 integration lead owns the shared-screen checkpoint before the remaining MVP implementation resumes. Track storage and Quit separately from workspace styling. Before accepting [#43](https://github.com/wl04/llm-recipes/issues/43), the integration lead repeats the gate for both MVP journeys as integrated flows.
