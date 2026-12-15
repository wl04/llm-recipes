# llm-recipes project instructions

## Repository structure

- `recipes/<recipe>/` contains a recipe entry page (`recipe.md`) and numbered experiment folders (`NNN-YYYY-MM-DD-description`) with `profile.yaml`, generated `configuration.md`, authored `summary.md`, and imported run data where present: `results.json` for a baseline experiment, `session-results.json` for a coding session.
- Container recipes include `setup.md` and `config/` (runtime selection, native settings, model locks, Pi metadata). Shared `runtimes/<runtime>/` directories own `runtime.json`, `container/` build inputs, and `scripts/` for preparation, serving, and checks. Runtime guides live under `docs/runtimes/`, client setup under `docs/clients/`, and [planned ExLlamaV3 trials](plans/exllamav3-rdna4-evaluation.md) under `docs/plans/`.
- `scripts/launch.py` provides the launcher CLI and `scripts/tui.py` the terminal dashboard, installed with the CLI and opened using `llm-recipes tui`. `scripts/launcher.py` provides recipe discovery, validation, command planning, and process operations shared by interfaces; it writes each instance's `facts.json` from deterministic host facts (`scripts/host_facts.py`). `scripts/paths.py` defines the machine roots and `scripts/install.py` installs the serving snapshot (see [machine roots](#machine-roots)). Shell entry points read the same rules from Python: `python3 scripts/paths.py` prints the data root and `python3 scripts/gpu_access.py` prints the container arguments that grant AMD GPU access.
- `scripts/doctor.py` provides read-only host/configuration/preparation diagnostics for `launch.py doctor`. Docker inspection is bounded and noninteractive; diagnostics must not launch containers or mutate model files.
- `scripts/readiness.py` combines diagnostics into effective recipe readiness for the CLI and TUI. Start preflight is fresh and separate from preparation; dashboard observations never authorize a start. Keep optional workflow assets separate from ComfyUI service requirements.
- `scripts/build_runtime.py` separates read-only pinned build planning from image execution. Its input snapshot, immutable image ID, and persisted provenance are shared-operation boundaries; do not rediscover a different recipe selection inside them. `scripts/lifecycle_locks.py` coordinates same-image builds and installation through locks outside artifact trees.
- `scripts/pinned_runtime_jobs.py` records installed-release preparation under the runtime prefix without a checkout or recipe. Missing-only publication checks the daemon identity and declared tag absence on the same local Unix connection used for the tag request. Do not reconnect for that mutation or retire build staging while daemon work may still use it. Verified reuse is not build or device evidence.
- `scripts/runtime_build_plan.py` captures a standalone build's tracked source, registry, install prefix, pins, and Docker input bytes without recipe discovery. `scripts/runtime_build_jobs.py` runs the approved closure under an installation/image guard and a job writer lease retained by the waiter. It records only an inspected, attempt-labelled immutable image ID under the scoped job; it does not publish tags or select a release for a recipe.
- `scripts/build_scratch_cleanup.py` removes only a finished attempt's receipted copied context. The review uses the scoped build job and exact file identities; execution takes the trial, job writer and installation guards, checks Docker and Linux mounts, and records the exact deletion before detaching it. Recovery reopens the same attempt. Keep approval, history, logs, immutable images, and trial evidence independent of scratch cleanup.
- `scripts/candidate_disposal.py` requires a durable creation receipt to discard an unused standalone image. `candidate_trial_retirement.py` can also retire explicitly reviewed, unmodified trial worktrees and records from a finished batch. It retains build evidence, test results and model outputs. `candidate_creation.py` pins the local builder's Unix socket inode for the waiter; inability to attest does not invalidate a build. The managed consumer scope is the complete installation and the build's Git registry, not the recipe catalog. Confirmation requires excluding outside references and writers. Disposal takes the exclusive prefix trial guard, then the build writer, registry family and installation guards. The final check reads canonical recipe references and selection history under the installation guard. It inspects primary images and image mounts of all containers, including stopped containers, on the same daemon-bound connection used for immutable-ID deletion. Unrecognized mount types and mounts without a confirmed immutable image ID block disposal. The job cleanup journal distinguishes a pending image from an interrupted deletion. An attempt-local disposal intent is durable before Docker receives DELETE and prevents subsequent test admission even after the cleanup journal retires.
- `scripts/runtime_candidate_tests.py` records a batch beside its scoped candidate build. It binds canonical recipe IDs, configuration, feature options and data-root identity to the build plan and immutable attempt. Test approval takes the journal guard, then the shared prefix trial and installation guards. Approval checks a receipted build image for durable disposal intent and verifies it on its receipted daemon before writing the batch. Test results remain separate from build success. Only confirmed failures qualify for a freshly reviewed retry; uncertain cleanup blocks repairs at the affected root. Reconciliation publishes only an outcome with matching durable cleanup evidence. Store bounded summaries, not raw service diagnostics.
- `scripts/runtime_trial_cli.py` attaches a successful standalone build to one canonical installed recipe and explicit data root. It checks the approved build closure and immutable image provenance before running the verifier. A changed installation within the same checkout, registry, and prefix requires explicit approval of that snapshot and starts a separate trial without prior smoke evidence. Adoption and rollback reuse the installed runtime selection stack; neither publishes Git changes nor removes the shared build image.
- `scripts/preparation_commands.py` builds preparation argv from explicit recipe/runtime/script paths, image identity and data root without discovery, filesystem mutation or host probes. Runtime host entry points share these builders. Use the host private interpreter for ComfyUI asset preparation; container commands use the selected image's `python3`. Operation labels identify preparation containers without treating them as serving instances.
- `scripts/preparation_jobs.py` persists versioned preparation observations under `<runtime prefix>/operations/preparation/<id>/`, outside replaceable snapshots and model trees. Callers supply the resolved selection and its pinned input closure. Journal writer leases are not artifact locks; recorded process identities, exit status and historical completion never authorize signalling, cleanup or service startup. Stage verification must confirm both selected artifacts and termination of owned execution.
- `scripts/preparation_runner.py` uses a private-interpreter waiter to retain execution guards even across sudo. The waiter gates command execution on published intent and process identity. Per-stage logs stay plain and progress observers read bounded chunks. External termination (including Docker) is checked separately from subprocess exit and artifact verification.
- `scripts/preparation_recovery.py` reopens abandoned jobs under their writer leases. Cancellation asks the waiter to stop its own process group; recorded PIDs are never used to signal. Recovery requires durable waiter termination evidence on the same boot and checks named Docker work separately. Explicit cancellation of abandoned Docker work validates operation and recipe labels and acts on the immutable container ID. Recovery does not certify artifacts or remove staging.
- Trial commands take a prefix-level trial guard before checkout-specific guards. Selection publication and rollback then take the installation, ComfyUI (when applicable), and data-root guards in that order. Trial rollback checks actual mounts by immutable container ID, including stopped containers and bind-backed volumes. Mount sources and protected paths must resolve on the local host; unavailable Docker state, inaccessible paths, or unrecognized mounts block rollback.
- `scripts/removal_safety.py` shares removal planning with the read-only preview. Legacy linked consumers, ambiguous paths, and transfer residue block deletion; no artifacts are transferred. Scope revalidation takes trial → installation → ComfyUI → data-root → baseline → output-ownership guards, then checks unresolved writers, actual Docker mounts, and Linux mount aliases before rechecking the plan and lock identities. Recovery may tolerate only ownership blockers explained by its saved entries; other operations and unrelated blockers still block. This guard does not authorize deletion.
- `scripts/removal_journal.py` persists deletion-only scope, progress, selected categories, and user-data approval under `<runtime prefix>/operations/removal/<id>/`, outside removable artifacts. Recovery refuses incompatible formats, including legacy transfer operations. Reopening syncs saved state before replay. The entry primitive requires approved scope, mount checks at both names, and exclusion of all writers, including uncoordinated same-user processes; a journal is not proof of those preconditions.
- `scripts/removal_execution.py` deletes a confirmed recipe scope, leaving shared bundles and caches regardless of consumer count. Recipe-owned user data requires separate confirmation. Recovery checks the saved root, recipe, entries, and categories under the same guards, and refuses widened scope. Deletion absence must be verified before retiring the journal.
- The managed start, preparation, and removal guards reject published removal journals in the runtime prefix even when every deletion entry is complete. Retirement is separate from entry deletion and requires final verification. An unpublished staging directory does not represent a removal operation.
- `scripts/baseline/` provides the baseline runner's result contract (`schema.py`), OpenAI-compatible request and stream handling (`api.py`), client statistics (`stats.py`), vision-check scoring (`vision.py`), results and coding-session rendering (`report.py`, `session.py`), and engine request-log parsing (`engine_log.py`). It also provides telemetry readers (`sources.py`, `monitor.py`), sampling (`sampler.py`), the run record and aggregation (`rawlog.py`, `aggregate.py`), the workload suite (`workloads.py`, `functional.py`), host preflight (`host.py`), the container lifecycle (`lifecycle.py`) and settle detection (`phases.py`), the runner (`runner.py`), run import into experiment folders (`importer.py`), and the command line (`cli.py`, started with `scripts/run_baseline.py`). See the [baseline contract](baseline.md).
- `scripts/generate_configurations.py` generates configuration guides and recipe experiment indexes from `recipes/*/*/profile.yaml`. Its `--check` mode leaves files untouched and exits with code 1 when generated content is outdated. It also renders an experiment's `results.json` or `session-results.json` into its matching marked block in `summary.md`; the two sources are mutually exclusive.
- `templates/recipe/` contains recipe and experiment templates. `templates/container/` contains container recipe setup and launch-manifest templates; `templates/runtime/` and `templates/runtime-guide.md` describe shared runtimes. [Authoring guide](authoring.md) describes how to use them.
- `tests/` contains CPU-only pytest tests that run without Docker, GPUs, or model-weight downloads.

## Launcher conventions

- Discover launchable recipes through `recipes/*/config/launch.json`. The recipe directory name supplies the recipe identifier.
- Dashboard membership lives in `<runtime prefix>/preferences/recipes.json`. Keep it separate from the installed catalog, selection stacks, and artifact ownership. Optional recipe-root `catalog.json` sets `status` to `active` or `archived`; keep it outside the recipe `config/` closure. Only scoped, valid members receive routine dashboard readiness probes.
- Keep API-server adapters and inference engines distinct. Supported adapter/engine combinations are `tabbyapi` / `exllamav3`, `strata` / `strata`, `comfyui` / `comfyui`, and `radiance` / `radiance`.
- The launch manifest selects the runtime and port; text-generation recipes also declare context, drafting, and vision defaults. Each recipe's data folder is `recipes/<recipe-id>/` under the data root, derived from the recipe directory name. The runtime descriptor declares the adapter, engine, and image. Keep native configuration separate from launch defaults. Dated profiles record the settings used for an experiment.
- `scripts/runtime_selection.py` stores a versioned acceptance stack per installed recipe. Discovery validates the canonical manifest before applying a verified runtime-only pin; it does not read trial manifests, call Git, or inspect Docker. Explicit container pins select both the build lock and release-specific artifact paths. Installer promotion can rebase a runtime locator only when the recorded closures match, and keeps the selected image ID and predecessor history.
- Keep recipe discovery, validation, and command planning separate from argument parsing and presentation. Process execution returns an exit status so another interface can reuse the same operations.
- Follow the public behavior documented in the [launcher guide](launcher.md), including instance identity, mounts, persistent logs, and process lifecycle.
- Keep client options, defaults, mounts, and operational-script output formats stable unless the task changes their contract. Commit formatting changes separately from behavior changes.

## Commands suggested by scripts

Print a short label, a blank line, and one shell-quoted command per line so each command can be copied directly. Render URLs on their own lines without shell quoting. Host scripts use `scripts/command_hints.py`. On a terminal, command and link hints appear in bold yellow. Set `NO_COLOR=1` for plain text. Redirected output, dumb terminals, stored diagnostics, and container recovery messages use plain text.

Human status messages use `scripts/terminal_output.py` for semantic colours and explicit text labels. Its terminal policy is shared with command/link hints. Preserve plain JSON and redirected output; do not embed terminal formatting in stored diagnostics.

| Entry point | When it suggests a command |
| --- | --- |
| `scripts/upgrade_runtime.py` | Resume, adopt, or discard a specific trial; run an optional per-recipe baseline; or publish the adoption and remove the worktree after installing the merged release. |
| `scripts/upgrade_strata.py` | Enter the candidate checkout, start one recipe or run its baseline, or push the adoption branch. |
| `scripts/run_baseline.py` / `llm-recipes-baseline` | Import a completed run from its matching checkout, stop conflicting instances, or recover a container after a failed stop. |
| `scripts/install.py install` | Stop running recipe containers before replacing the installed snapshot. |
| `llm-recipes doctor` | Refresh expired launcher credentials with `llm-recipes authenticate` when Docker inspection fails. |
| Strata runtime `scripts/serve.py` | Repeat model preparation from the host when weights or preparation metadata fail validation. Use the original data root. |
| `scripts/generate_configurations.py --check` and `scripts/generate_tui_screenshots.py --check` | Regenerate stale documents or screenshots. |
| `scripts/record_fixtures.sh` | Review the captured changes and run the repository checks. |

Use the recipe and environment defaults when they reproduce the intended action. Include arguments that identify a trial, run, or nondefault location. Keep dry-run commands and machine-readable output suitable for their existing consumers.

## Development dependencies and checks

Use Python 3.14 or later, as specified in `pyproject.toml`. Install the pinned development dependencies into the repository virtual environment:

```bash
uv venv --python 3.14 .venv
uv pip install -p .venv -r dev-requirements.txt
```

Development dependencies are separate from container runtime dependencies in `runtimes/<runtime>/container/requirements.lock`.

Run the same CPU-only checks locally and in CI:

```bash
bash scripts/check.sh
```

The script runs Ruff lint and formatting checks, the `typos` spell checker, mypy, pytest, generated-document checks, and ShellCheck. Shell entry points are hand-formatted; ShellCheck is the only shell check. The workflow is `.github/workflows/check.yml`, which runs the script on the interpreter floor that `requires-python` in `pyproject.toml` declares. If ShellCheck is unavailable locally, the script skips shell checks with a warning; CI requires it.

During the launcher transition, the default pytest selection from the repository root runs only `tests/test_documentation_links.py`. The legacy application tests are opt-in, not deleted. Run a specific module explicitly when needed, for example `.venv/bin/python -m pytest tests/test_pi_config.py`. Only run `bash scripts/check.sh --legacy-tests` (all checks including the full legacy suite) or `.venv/bin/python -m pytest tests` (all tests) when specifically requested. Do not report the default gate as full application coverage.

At the Wave 0 archive move, restore `testpaths = ["tests"]` for the new active suite and retire the legacy flag. Each implementation lane must port applicable behavior tests or write new ones before implementing its feature. The default gate must collect the new tests automatically and exclude `legacy/`.

`pyproject.toml` defines the default mypy targets and external-import exceptions. `check.sh` invokes mypy separately for Strata and ComfyUI because runtimes carry same-named helper modules. Run `bash scripts/check.sh` to check all runtimes. `mypy_path` points at `scripts` so a single-file invocation resolves first-party modules.

`pyrightconfig.json` governs editor-side Pyright analysis, targets Python 3.14, and sets the module
search paths. A missing-import exemption sits on the individual import statement that names a module
available only inside a container image, so first-party imports in the same file stay checked. mypy
remains the strict CI gate; Pyright provides editor feedback. Both report unused suppressions, but
their type models differ: review checker disagreements rather than requiring identical diagnostics.
Prefer a checker-specific suppression when only that checker needs it, and name the rule and reason.

`.typos.toml` holds the `typos` exclusions, and the HIP probe directory keeps clangd
configuration in `.clangd`. Exceptions should use the narrowest practical scope and retain
unrelated checks; a file-wide exception also suppresses future matching findings in that file. Each
tracked
exception belongs to a checker that a documented workflow runs: `scripts/check.sh` covers Ruff,
typos, mypy, pytest, the generated-document check, and ShellCheck; the editor runs Pyright from
`pyrightconfig.json`; clangd reads `.clangd` wherever it starts. Findings from analysis tooling
that exists only on one workstation stay advisory: they inform review, and neither their
configuration nor their stored dispositions belong to this repository.

Any check required to fail CI belongs in `scripts/check.sh`. An unanswered scanner lane is
unconfirmed, not clean.

After editing profiles or adding results, follow [generation instructions](authoring.md#generate-configuration-guides) and commit profiles with generated Markdown. Preserve generated-section markers. Update templates and the authoring guide when changing structure or conventions.

Refresh the README and launcher guide screenshots with `.venv/bin/python scripts/generate_tui_screenshots.py`. The generator renders the dashboard headlessly with the tracked manifests and a sample instance. Commit changed SVGs under `assets/tui/` with the UI changes. The check script verifies that the images match the current rendering.

## Machine roots

Normal serving runs from the installed snapshot `~/.llm-recipes/app` (`LLM_RECIPES_RUNTIME` prefix; its own venv and `llm-recipes` / `llm-recipes-baseline` shims symlinked into `~/.local/bin`). `python3 scripts/install.py install` refreshes it. Development and tests can run scripts from the checkout. Keep `~/.local/bin` on `PATH` so the shims resolve. The data root is `~/llm-recipes` (`LLM_RECIPES_HOME`): `models/<model-id>/` source bundles, `recipes/<recipe-id>/` recipe-owned data including `prepared/`, `.cache/`, `baselines/`, `logs/<instance>/` with each instance's `facts.json`.

The installer CLI requests sudo credentials before checking for running containers; `--force` skips that check and prompt. Installation itself runs as your regular user. The installer serializes updates with a prefix-level lock. Code is staged in `app.new`; activation keeps the previous snapshot in `app.prev` and restores the active snapshot and shims if activation fails. Virtual environments stay at `environments/<key>` under the runtime prefix, keyed by Python and pinned dependencies; `app/.venv` links to the matching environment. Matching environments are reused. Unrelated executables or symlinks in the command destinations are preserved and reported as conflicts.

For development, `install --skip-deps` uses the Python interpreter that runs the installer instead of creating a private environment. Use the development virtual environment and keep it available to the installed commands.

## Workstation validation

Run GPU/Docker checks only when explicitly invoked on the target workstation: image builds, `check_image.py`, server startup, and generation checks. Follow the recipe's `setup.md`. Report CPU validation separately from GPU behavior verified on the workstation.

---

[All recipes](../README.md) · [Authoring](authoring.md) · [Launcher](launcher.md)
