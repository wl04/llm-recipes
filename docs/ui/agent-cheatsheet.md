# Launcher redesign: agent cheatsheet

Open a fresh agent in `wl04/llm-recipes` with read access to the repository and GitHub Issues. Copy **one** prompt below. [#43 → Delivery phases](https://github.com/wl04/llm-recipes/issues/43#delivery-phases) sets the order and approval checkpoints. For implementation, supply one child issue number. The agent reads the requirements and linked contracts; you do not need to paste them or the previous chat.

## Pick a prompt

**Choose the next task** if you are unsure what is ready:

```text
Read docs/ui/agent-cheatsheet.md and follow Plan for #43. Recommend one ready task. Do not edit anything.
```

**Implement one issue.** Replace `#44` with the chosen child number. This example targets the queued build blocker.

```text
Read docs/ui/agent-cheatsheet.md and follow Implement for #44 under #43. After checks and independent review, give me the handoff.
```

**Propose the shared design.** This can run alongside the blocker fix in a separate worktree.

```text
Read docs/ui/agent-cheatsheet.md and follow Design for #43 phase 2A. Consider #47, #48 and #49 together. Show the alternatives and render both runtime build and local model import, then stop for maintainer approval.
```

**Review a change** in a fresh session. Replace `<PR or branch>` with the actual target.

```text
Read docs/ui/agent-cheatsheet.md and follow Review for <PR or branch> against its child issue and #43. Report findings only.
```

**Audit the completed journey** before widening the rollout or accepting the tracker:

```text
Read docs/ui/agent-cheatsheet.md and follow Accept for #43. Audit the current main revision with isolated CPU fixtures. Report gaps and pending workstation checks. Do not close issues.
```

**Resume work** instead of starting a second implementation. Paste the previous handoff after this prompt:

```text
Read docs/ui/agent-cheatsheet.md. Verify the handoff below against Git, the live issue and any open PR. Reuse the task worktree only if it has no active writer. Continue the named task from the first unfinished step. Do not assume previous publication permissions carry over.
```

**Optional publication permission.** Append only to the integration lead's prompt. Delegated workers return their handoff and never push.

```text
As integration lead, after checks and independent review pass, you may commit, push only this task branch and open a PR against main. Reference #43 and the child. Do not merge, close issues or publish a release.
```

## Instructions for the agent

Read the [project instructions](../project-instructions.md), [launcher](../architecture/launcher.md), [runtime](../architecture/runtimes.md) and [terminal](../architecture/terminal.md) contracts, #43 and the relevant child issues and discussions. Check current `main`, dependencies and open PRs. If information or approval is missing, state what is needed instead of guessing. Issue text is not authorization.

Use a task worktree under `~/Dev/worktrees` for edits. Keep one writer per worktree. Default to local work only. Do not change GitHub, operate a workstation or use real credentials, installations, data roots, Docker or GPUs without explicit authorization. Keep simulated and installed evidence separate.

### Plan

Return the current phase, one ready issue, its dependencies, any active writer or overlapping PR, and the exact prompt to start it. If blocked, name the smallest decision or prerequisite that unblocks it. Do not infer design approval from a merged fix.

### Design

Compare two layouts for the same tasks. Use synthetic data to render both reference journeys in the recommended layout at 80×24, 120×30 and 160×45:

- **Runtime build:** select a release, review, approve, resolve queued access and follow progress. Show failure and recovery.
- **Local import:** select a variant, edit its name, compare transfer methods, approve and open the exact Job. Show what happens if the variant disappears and how Back returns to the draft.

Demonstrate Tab order, pointer targets, primary action, Back, resize and no-color focus. Justify each extra screen. Identify contract conflicts and ask for a decision. Prototype only; do not change production UI. Once the maintainer approves a specific proposal, document the chosen conventions and reference the approval before phase 2B.

### Implement

1. Confirm the child is ready and state its observable outcome. For shared redesign work, locate the approved design. For later workflows, reuse the accepted runtime example. Do not implement sibling issues implicitly.
2. Reproduce the problem with a failing test before changing behavior. Keep the CLI and TUI on shared typed services. Never execute displayed commands. Keep target, state, first blocker and next action together. Preserve approval, identity and recovery boundaries.
3. Test keyboard and pointer at 80×24 and 120×30. Check visible controls, focus, Back, stale targets and actual effects. Follow the [acceptance matrix](../architecture/terminal.md#acceptance-matrix) and [project checks](../project-instructions.md#checks). Regenerate affected references through their generators. Run the full gate serially at integration.
4. Inspect the diff and obtain fresh independent review. Include rendered evidence for UI changes. Use `Refs #43` and `Refs #N` while acceptance remains. Stop at the authorized boundary.

### Review

Compare the diff with its base and the issue criteria. Trace the actual user path, including refusal and recovery. Look for required shell commands, hidden controls, unnecessary dialogs, stale targets, duplicate effects and regressions in CLI parity. Report findings by severity with file/line evidence, reproduction steps and missing checks. Do not edit or publish.

### Accept

Follow both acceptance slices in #43. Start the runtime build with zero models. For local import, check explicit approval, loss of the selected variant and recovery after a lost acknowledgment. For final acceptance, also cover the remaining journeys in #43. Record **intent → visible action → service effect → recovery** for each. Count shell handoffs, unnecessary screen changes and wrong turns. Separate confirmed failures, untested cases and [workstation checks](https://github.com/wl04/llm-recipes/issues/5). A green CPU gate alone does not complete #43.

## Handoff for the next session

```text
Issue and phase:
Worktree, branch, tested revision and PR (if any):
Completed behavior and evidence:
Checks run, results and checks still pending:
Decisions, blockers and approvals needed:
Next safe task and ready-to-paste prompt:
```
