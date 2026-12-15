# Harbor evaluation and unattended agent jobs

## Goal and boundaries

Add reproducible task-level evidence alongside the serving baseline, then optionally reuse the execution path for bounded maintenance and investigation jobs. Implement three stages with an explicit acceptance gate between them. Completing benchmark integration does not require implementing unattended jobs.

Responsibilities remain separate:

- **llm-recipes launcher:** prepare and serve models, select runtime configuration, manage instance ownership, and record host facts.
- **Existing baseline:** measure serving performance and basic API functionality. Preserve its suite, result schema, and command behavior.
- **Harbor:** run a pinned agent in isolated task environments, execute verifiers, and retain trajectories and artifacts.
- **llm-recipes integration:** bind task runs to recipe provenance, enforce local execution policy, and publish experiment summaries.

Start with text-generation recipes using OpenAI-compatible endpoints. ComfyUI, multimodal tasks, training, cloud execution, and a general-purpose workflow service are outside the initial scope. Harbor is Apache-2.0 licensed; review licenses for the selected tasks, agents, images, and models separately.

## Architecture and operating policy

```text
llm-recipes launcher → Strata / TabbyAPI → inference endpoint
                                               ↑
Harbor → isolated task environment → pinned Pi agent
       → separate verification → outcome + trajectory + artifacts
                                               ↓
llm-recipes experiment report ← normalized task results
```

Use Harbor as a separately pinned tool environment, not an unconditional launcher dependency. Choose a compatible Python version for that environment independently of the repository's Python 3.14 floor. Pin Harbor, Pi, its Node runtime, task revisions, and container images; capture transitive dependency resolution with supported tooling. Do not use floating package versions or dataset aliases for recorded comparisons.

Use a minimal Pi configuration first. Do not inherit the operator's home directory, agent instructions, extensions, MCP credentials, or mutable model catalog. A representative daily-use Pi configuration can be a separately named and pinned evaluation profile.

Run one task at a time against one serving instance. Do not overlap task execution with the performance baseline. Record agent thinking, sampling, context, output limits, and tool policy explicitly; baseline settings are not automatically suitable for coding tasks.

Container isolation is not sufficient when host mounts or privileges undermine it. Task environments receive no Docker socket, host home, model storage, production checkout, or unrelated secrets. Restrict network access to the inference endpoint and explicitly required task services. Stage approved dependencies before the agent phase where possible. Keep verifier inputs and reference solutions inaccessible to the agent. Inspect extracted artifacts as untrusted files and never execute them on the host during collection or rendering.

## Stage 1 — Prove local feasibility

### Deliverable

A documented, repeatable pilot using Harbor and Pi against one explicitly attached local recipe, with raw artifacts and a short feasibility report. No launcher lifecycle changes or experiment-schema extension are required.

### Implementation

1. **Resolve a reproducible toolchain.** Consult current Harbor and Pi documentation, select exact compatible releases, and verify the Pi adapter's custom-endpoint and Chat Completions support in those releases. Approve the optional dependency boundary before installing it. Record runtime versions, task source revision, image digests, and tool configuration with the pilot.
2. **Choose a bounded workload.** Start with a trivial locally authored task to test plumbing, then 3–5 Terminal-Bench tasks covering repository editing, shell/data work, and debugging. Inspect task resources, network needs, licenses, and verifiers before execution. Exclude tasks requiring a second GPU or unsupported services. Select tasks before inspecting candidate-model scores.
3. **Attach without assuming ownership.** Start the inference server through the existing launcher. Capture its instance identity, facts, effective configuration, model ID, context limit, and endpoint. Harbor must not stop or reconfigure this instance. Use an isolated agent provider configuration rather than changing the operator's Pi catalog.
4. **Verify container-to-server connectivity.** Check the actual route from the selected task environment; container loopback is not host loopback. Restrict endpoint exposure rather than broadly publishing inference to the LAN. Test streamed text, native tool calls, tool-result continuation, and representative multi-turn history. Confirm what usage and timing fields are actually available.
5. **Set explicit budgets.** Use concurrency one, bounded agent and verifier timeouts, and supported turn/output limits. Separate environment preparation, agent work, and grading timings. A shortened budget is a local profile, not the upstream leaderboard protocol. Measure initial image-build time and disk use separately from warm runs.
6. **Validate scoring and artifacts.** Run the reference solution and a no-op/known-failing attempt to demonstrate that the selected checks discriminate success. Capture verifier output, task outcome, trajectory, final artifacts, and server logs. Exercise interruption and cleanup; retain partial evidence without leaving untracked task containers.
7. **Record workstation observations.** Measure host RAM headroom, disk use, and model-server impact while a task is active. Treat recorded recipe hardware as provenance, not proof of current free capacity. Estimate larger-run costs from this pilot rather than token throughput alone.

### Acceptance gate

- The pinned Pi agent completes the trivial task through the local endpoint, including a tool-result round trip.
- Every selected task has a working environment and demonstrated verifier controls. Model failures remain valid observations and do not block feasibility acceptance by themselves.
- Completed, failed, timed-out, and interrupted attempts retain identifiable artifacts and cleanup status.
- The original serving instance and operator configuration remain unchanged.
- A pilot report states tested recipe/runtime versions, resource requirements, compatibility gaps, and measured run durations.

If endpoint compatibility or verifier isolation is inadequate, stop and propose the smallest explicit fix. Do not silently substitute an agent, cloud provider, dataset, or weaker network policy. Stage 2 begins only after the pilot is accepted.

## Stage 2 — Integrate task benchmarks with experiments

### Deliverable

A separate task-evaluation workflow with repeatable manifests, robust execution, a versioned result contract, and experiment import/rendering. Keep Harbor's original job outputs as evidence; normalized results are not a replacement for them.

### Work packages

#### A. Configuration and CLI

- Add a dedicated command surface rather than extending the fixed baseline workload sequence. Use `scripts/run_evaluation.py` and a narrow `scripts/evaluation/` package as the proposed checkout entry point and implementation boundary. Final installed shim and TUI integration are optional follow-ups, not prerequisites.
- Support explicit preparation, run, render, and import operations. Dry-run planning must not download tasks, pull images, start containers, or mutate serving configuration.
- Define a versioned run manifest containing recipe/instance binding, agent/toolchain pins, dataset and task identities, image digests, exact selected task list, task resources, attempt count, request policy, timeouts, and output location. Resolve moving upstream references only during an explicit preparation step; run and rerender use the saved inputs.
- Preserve attached-server mode. Add managed-server mode only through existing launcher lifecycle boundaries: preflight conflicts, start a uniquely owned instance, wait for readiness, and stop only that instance. Define keep-running behavior explicitly. Never stop another workload to make room.
- Store outputs under a proposed `evaluations/<recipe>/<run-id>/` directory beneath the existing data root, using `scripts/paths.py`. Keep large trajectories, images, and logs out of Git. Prevent overlapping runs against the same endpoint using owned run state, with explicit stale-state recovery.
- Invoke Harbor as a subprocess through a narrow adapter. Validate its version and expected result format; do not depend on undocumented internal objects or implement another scheduler around it.

#### B. Result and provenance contract

Record these fields with explicit unavailable values rather than fabricated zeros:

| Area | Required evidence |
| --- | --- |
| Identity | Integration schema version, run ID, timestamps, recipe and instance identity, source checkout revision and configuration hashes |
| Execution | Harbor, Pi, Node and Python versions; agent configuration hash; actual model ID and endpoint identity without credentials |
| Task | Dataset release and immutable revision, task ID and content hash, image digest, selected-list hash, attempt index and supported seed |
| Policy | Thinking/sampling settings, context/output/turn limits, tool configuration, network policy, CPU/RAM limits, timeouts and retry policy |
| Outcome | Passed, failed verification, agent error, infrastructure error, timeout, or interrupted; reward values and failure details |
| Timing and usage | Preparation, agent, verifier and total duration; input/output/cache tokens where reported; model/tool call counts |
| Resources | GPU and host measurements where attributable; measurement source and sampling limitations |
| Artifacts | Relative references and checksums for original Harbor results, trajectory, verifier output, patch or other outputs, and logs |

Keep cleanup failures separate from task correctness. Preserve raw upstream statuses alongside normalized categories. Never infer correctness from the agent's final message or a successful process exit alone. Distinguish task-terminal outcomes from an integration process failure so scripts can detect both without discarding valid failed-task results.

Use task-level usage from agent/Harbor evidence when available. Do not infer it from a shared, unfiltered server log. Label machine-wide memory and GPU samples as shared measurements when attribution is incomplete. Reuse baseline telemetry readers only where their boundaries fit; the baseline runner is not the task scheduler.

#### C. Scoring and comparison policy

- Freeze a 10–15-task Terminal-Bench regression profile after the pilot. Select it for workload coverage and workstation feasibility, not favorable model outcomes. Record it as a named local subset; do not label its score as the full benchmark score.
- Add 5–10 independently authored repository tasks, initially a small core and then broader coverage. Use frozen source snapshots, explicit requirements, hidden checks, and known-good reference solutions. Keep development tasks distinct from a held-out set.
- Report each suite separately. Include solved tasks, completed/attempted counts, infrastructure errors, timeouts, token usage, and end-to-end duration. Never silently remove failed infrastructure attempts from a denominator. Show both scheduled attempts and any documented evaluable subset.
- For repeated runs, report success frequency and per-task variation rather than only the best attempt. Keep retries visible as new attempts; an infrastructure retry must not overwrite the original record. Use identical task lists, budgets, agent configuration, and hardware for model comparisons.
- Report successful-task time alongside failures, timeout counts, and total runtime so a model that fails quickly does not appear more efficient. Small subsets are regression signals, not precise rankings.
- A full Terminal-Bench run or SWE-bench subset is an explicitly selected deeper profile. Resolve its resources and protocol separately; do not automatically run it after every baseline.

#### D. Import, rendering, and documentation

- Introduce a dedicated `evaluation-results.json` experiment input and generated summary block after the pilot establishes the minimum contract. Keep baseline `results.json` and coding `session-results.json` unchanged.
- Use separate numbered experiments for baseline, coding-session, and evaluation results. Accept at most one of `results.json`, `session-results.json`, and `evaluation-results.json` per experiment; preserve authored experiments without machine-readable results. Require the matching result file when importing a run. Link related experiments by recorded configuration identity and authored references.
- Validate recipe/runtime configuration hashes at import, stage publication atomically, preserve original result evidence, and reject missing artifacts or mismatched provenance. Define a portable artifact reference/export convention so committed summaries do not depend on an undocumented absolute workstation path.
- Update `scripts/generate_configurations.py`, relevant experiment templates, the authoring guide, and project instructions for the new result kind. Preserve existing generated markers and baseline/session rendering behavior.
- Document installation, preparation side effects, resource budgets, local subset labeling, failure recovery, artifact retention, and manual cleanup. Command hints follow `scripts/command_hints.py` conventions.

### Tests and acceptance gate

Follow TDD for behavior changes. CPU-only tests use fixture Harbor outputs and fake processes/endpoints; normal CI must not require Docker, GPUs, cloud credentials, or model downloads.

Cover manifest validation and deterministic identities; unsupported versions; malformed/truncated results; unavailable usage; task failure versus infrastructure failure; timeout and interruption; owned-process cleanup; attached-server preservation; endpoint locking; secret redaction; path traversal and unsafe artifact links; atomic import; conflicting result kinds; deterministic rendering; existing baseline/session compatibility; and generation/check behavior for result-free authored experiments.

Run `bash scripts/check.sh`. Separately, on an explicitly authorized workstation run, execute the pinned subset on at least two recipe configurations with the same protocol, import both, and inspect several trajectories manually. Accept Stage 2 only when reports are reproducible from retained inputs, every task outcome is accounted for, and the existing launcher/baseline workflows remain intact.

## Stage 3 — Optional bounded unattended jobs

### Deliverable

An explicit foreground batch command that runs independent maintenance or investigation tasks sequentially and returns reviewable artifacts. It can run unattended overnight, but it is not a daemon or persistent queue service.

### Implementation

1. **Define a job manifest.** Each entry names its input repository commit or explicit file bundle, instruction, approved environment, agent profile, budgets, completion checks, and expected artifact types. Reuse Stage 2 execution and provenance only where the contracts match. Require human review when correctness cannot be automatically established; successful execution is not an accepted change.
2. **Freeze input safely.** Use a clean commit snapshot by default, without credentials or full repository history. For uncommitted work, require an explicit snapshot selection and record its content hash; never implicitly copy ignored/untracked files. Do not run jobs in the operator's working tree. Define submodule and large-file handling explicitly, refusing unsupported inputs rather than fetching them silently.
3. **Package the task for Harbor.** Stage approved dependencies and fixtures, expose only allowed input paths and services, and use a fresh workspace per attempt. Initial jobs are independent; no job consumes another job's unreviewed patch.
4. **Collect outputs defensively.** Save a patch including added/deleted text files, a concise report, check results, trajectory, and a manifest of additional artifacts. Bound output sizes, reject path escape and unsafe links, and never automatically apply or execute returned content. Specify supported binary artifact handling rather than silently omitting it. Apply exported patches only in a separate verification sandbox when checking reproducibility.
5. **Retain batch state.** Write a manifest and per-job terminal outcomes incrementally. Continue after ordinary task failure when configured, but stop on a shared endpoint failure, resource exhaustion, or containment problem. On cancellation, stop owned execution, mark unstarted jobs clearly, and keep completed results. Rerunning selected failed jobs creates a linked new run, not an automatic retry loop or hidden resume.
6. **Provide a review summary.** Show source identity, changed paths, available checks, agent/verifier outcomes, elapsed time, and artifact locations. Mark outputs pending human acceptance. Publishing a PR, committing, pushing, merging, deploying, and modifying production state remain manual actions outside the job runner.

Start with two templates: a repository maintenance task producing a patch, and a log/build investigation producing a report plus structured evidence. Deterministic parsing and calculations remain in ordinary scripts; the agent handles diagnosis and changes that require judgment.

### Tests and acceptance gate

Extend CPU fixtures for clean and explicit dirty snapshots, excluded secrets, file additions/deletions, oversized and malicious artifacts, binary-output policy, sequential ordering, continue/stop policy, cancellation, and preservation of the original checkout. Verify patch replay and checks in a fresh sandbox without changing the original repository.

Run `bash scripts/check.sh`. On an explicitly authorized workstation, execute one maintenance job and one investigation job. Manually review their artifacts and demonstrate a failed/interrupted job without losing earlier results. Accept only when the source checkout remains unchanged, outputs can be traced to their inputs, and no automated publishing path exists.

## Delivery sequence and effort

| Milestone | Dependency | Planning estimate |
| --- | --- | --- |
| Stage 1: feasibility pilot | Approved toolchain and workstation execution | 2–4 focused engineering days |
| Stage 2: benchmark integration | Accepted Stage 1 and agreed result contract | About 1–2 weeks total including Stage 1 |
| Stage 3: bounded unattended jobs | Accepted Stage 2 and a concrete job backlog | Another 3–5 focused engineering days |

These estimates exclude long benchmark runs, model downloads, and significant upstream compatibility fixes. Re-estimate after Stage 1. Task authoring, verifier quality, network-policy support, and result-format stability are the main uncertainties.

Implement and review cohesive changes in this order: pilot configuration and evidence; CPU-tested manifest/result adapter; run lifecycle and artifacts; import/render/docs; regression profiles and workstation acceptance; optional job packaging and review outputs. A persistent queue, scheduling service, sophisticated resume, dashboard, cloud workers, training pipeline, and PR automation require separate plans.

## References

- [Baseline contract](../baseline.md), [launcher](../launcher.md), [authoring](../authoring.md), and [project instructions](../project-instructions.md).
- [Harbor repository and license](https://github.com/harbor-framework/harbor), [documentation](https://docs.harborframework.com/), [agent integrations](https://docs.harborframework.com/agents/pre-integrated-agents.md), and [endpoint routing](https://docs.harborframework.com/agents/base-url-management.md).
- [Harbor cookbook](https://github.com/harbor-framework/harbor-cookbook) for tasks, multi-container environments, custom tools, skills, and artifacts.
- [Terminal-Bench resource policy](https://www.tbench.ai/news/terminal-bench-4-0) and [verifier hardening](https://www.tbench.ai/news/terminal-bench-4-1). Select and verify the exact supported release during preparation; announcements are not dependency locks.
- [SWE-bench evaluation](https://www.swebench.com/SWE-bench/guides/evaluation/) and [SWE-bench Pro V2](https://github.com/scaleapi/SWE-bench_Pro-os/tree/main/v2) for optional later profiles.
