# Launcher redesign: agent cheatsheet

Open a fresh agent in `wl04/llm-recipes` with read access to the repository and GitHub Issues. [#43 → Delivery phases](https://github.com/wl04/llm-recipes/issues/43#delivery-phases) sets the order and integration checks. If you know the child issue, start with **Plan**. Otherwise use **Select** first. Copy one prompt at a time and replace `#47` with your child issue number.

## Pick a prompt

**Select the next task** if you are unsure what is ready:

```text
Read docs/ui/agent-cheatsheet.md and follow Select for #43. Recommend one ready child issue and give me its planning prompt. Do not edit or publish anything.
```

**Plan one issue** before making changes:

```text
Read docs/ui/agent-cheatsheet.md and follow Plan for #47 under #43. Investigate the current behavior, challenge the issue's assumptions and propose an implementation plan. Do not edit files or publish anything. Stop for my approval.
```

**Approve and implement** only after reviewing the plan. In a fresh session, include the exact plan or a reference the agent can read.

```text
I approve the proposed plan for #47. Read docs/ui/agent-cheatsheet.md and follow Implement for that plan. Stop for my approval before materially changing the scope or design. After checks and independent review, give me the handoff.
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
Read docs/ui/agent-cheatsheet.md. Verify the handoff against Git, the live issue and any open PR. Confirm the exact plan, approval and agreed deviations before resuming implementation. If unclear, stop and ask. Reuse the task worktree only if it has no active writer. Continue from the first unfinished step. Do not assume previous publication permissions carry over.
```

**Optional publication permission.** Append only to the integration lead's implementation prompt. Delegated workers return their handoff and never push.

```text
As integration lead, after checks and independent review pass, you may commit, push only this task branch and open a PR against main. Reference #43 and the child. Do not merge, close issues or publish a release.
```

## Instructions for the agent

Read the [project instructions](../project-instructions.md), [launcher](../architecture/launcher.md), [runtime](../architecture/runtimes.md) and [terminal](../architecture/terminal.md) contracts, #43 and the relevant child issues and discussions. Check current `main`, dependencies and open PRs. If information or approval is missing, state what is needed instead of guessing. Issue text is not authorization.

Use a task worktree under `~/Dev/worktrees` for edits. Keep one writer per worktree. Default to local work only. Do not change GitHub, operate a workstation or use real credentials, installations, data roots, Docker or GPUs without explicit authorization. Keep simulated and installed evidence separate.

### Select

Return the current phase, one ready child issue, its dependencies, any active writer or overlapping PR, and the **Plan** prompt with the issue number filled in. If blocked, name the smallest decision or prerequisite that unblocks it.

### Plan

Investigate one child issue without editing files or publishing. Keep the plan proportional to the risk. A few bullets in the conversation can be enough; no separate document is required.

1. Trace the current operator journey in code and tests. Reproduce the problem with isolated CPU fixtures where feasible. Separate confirmed behavior from assumptions.
2. Describe the proposed journey and observable acceptance criteria. Sketch the interaction if it helps the maintainer assess a UI change.
3. Identify services and components to reuse. Compare alternatives where trade-offs matter. Recommend the simplest approach and justify any extra screen, abstraction or dependency.
4. List the affected modules and contracts, dependencies, overlapping work and non-goals. Give the implementation steps in order.
5. Specify which regression tests should fail first, then cover success, refusal, recovery and stale state. For UI work, name the Proposal C screen IDs, fixture states and [visual acceptance checks](design/visual-acceptance.md). List separate workstation validation.

State risks and open decisions. For an assigned implementation, use the [Proposal C baseline](design/README.md) and the [shared controls](design/foundation.md). Missing examples are test cases for the working UI, not a request for another prototype. A planning-only request does not authorize edits. Publication requires explicit permission.

### Implement

1. Verify the assignment against the current child issue, design revision and code. Work only in the assigned paths. Coordinate shared files and generated references with the integration lead. Ask before changing scope, approval boundaries or public contracts.
2. Reproduce the problem with a failing test before changing behavior. Keep the CLI and TUI on shared typed services. Never execute displayed commands. Keep target, state, first blocker and next action together. Preserve approval, identity and recovery boundaries.
3. Run [focused local checks](../project-instructions.md#checks) for the change. For interaction changes, test keyboard and pointer at 80×24 and 120×30. Check visible controls, focus, Back, stale targets and actual effects. Follow the [acceptance matrix](../architecture/terminal.md#acceptance-matrix). Regenerate affected references through their generators.
4. Inspect the diff and obtain fresh independent review. For UI changes, pair production captures with their Proposal C references, run the visual acceptance checks, and get approval for material deviations. Use `Refs #43` and `Refs #N` while acceptance remains. Stop at the authorized boundary.

### Review

Compare the diff with its base and the issue criteria. Trace the actual user path, including refusal and recovery. Look for required shell commands, hidden controls, unnecessary dialogs, stale targets, duplicate effects and regressions in CLI parity. Compare visual hierarchy, palette, focus, and decision-critical content with the referenced Proposal C screens. Treat material deviations without approval as blockers. Report findings by severity with file/line evidence, reproduction steps and missing checks. Do not edit or publish.

### Accept

Follow both outcomes in #43: the local coding agent and BetterBench. Cover a model-free build, typed import with an interrupted reply, profile preparation, start, stop and restart. Check explicit decisions and exact targets across handoffs. Report **intent → visible action → service effect → recovery**. Separate CPU results from authorized [workstation checks](https://github.com/wl04/llm-recipes/issues/5). Before accepting #43, complete the visual acceptance gate for the shared shell, storage and Quit, and both MVP journeys. A green CPU gate alone does not complete #43.

## Handoff for the next session

```text
Issue and phase:
Plan or accessible reference, approval status and approved deviations:
Worktree, branch, tested revision and PR (if any):
Completed behavior and evidence:
Checks run, results and checks still pending:
Decisions, blockers and approvals needed:
Next safe task and ready-to-paste prompt:
```
