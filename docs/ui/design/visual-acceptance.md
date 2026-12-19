# Proposal C visual acceptance

Treat a material visual deviation as an acceptance blocker until it is fixed or the maintainer approves it. Compare the production Textual screen to the applicable Proposal C reference. Review equivalent information hierarchy and interaction, not pixel equality between a terminal and a browser.

## Evidence and criteria

1. Name the Proposal C screen ID, design revision, production commit, fixture state, terminal size and theme. Use isolated CPU fixtures. For a state without a frame, such as the normal data-store chooser, name the shared patterns it must follow. Do not use the unreadable-store reference (X04) for a verified empty store.
2. Pair actual Textual captures with the reference at 80×24 and 120×30. Check the 160×45 reflow. Compare groupings, density, target and state, the first blocker, and primary and safe exit actions. Decision-critical facts must be visible before approval without scrolling. Put technical evidence behind explicit Details. Check focus, hit targets, and the distinction between Back, Quit and cancellation.
3. Check dark and light against the [reference palette](../../../scripts/ui_preview/templates/terminal.css). Track surfaces, text, selected rows, focus, primary actions and state colors by semantic role. Record expected and observed values for material palette deviations. If the maintainer approves a terminal-specific substitute, record the approval with the affected expectation. In monochrome, verify that text and focus cues convey state and priority without color. `NO_COLOR` SVGs show simulated cue evidence only. They use truecolor export and do not establish the palette of a monochrome terminal.
4. Require independent review for a material change to layout, emphasis or palette. Record approved deviations with their screen ID and reason. Do not change the reference or accept a production snapshot merely to make a check pass.

## Automated checks

The `layout` lane captures actual Textual states and protects layout and behavior. Its documentation screenshot drift check compares against production captures, not the browser proposal. Keep conformance checks separate from drift checks. Use visible terminal content, measured geometry and rendered styles for conformance; do not use a browser-to-terminal pixel diff.

Run the strict check for the uncached build review and Details (B02/B03):

```sh
.venv-launcher/bin/python -m pytest -q tests/tui/reviews/test_proposal_c.py --proposal-c
```

The test records production SVGs and reports missing information, layout differences and palette mismatches by screen, size and theme. Without `--proposal-c`, the layout lane runs the audit and checks the common interaction invariants. Use `-rP` to see the captures and gap report for passing audit cases. A passing audit is not visual approval. Make strict conformance required in the layout lane when the [catch-up scope](https://github.com/wl04/llm-recipes/issues/80) passes. Keep strict failures visible and do not register nonconforming captures as approved baselines.

[#80](https://github.com/wl04/llm-recipes/issues/80) owns visual catch-up for the already shipped shared screens, including the data-store chooser and Quit. The #43 integration lead owns the shared-screen checkpoint before the remaining MVP implementation resumes. Track storage and Quit separately from workspace styling. Before accepting [#43](https://github.com/wl04/llm-recipes/issues/43), the integration lead repeats the gate for both MVP journeys as integrated flows.
