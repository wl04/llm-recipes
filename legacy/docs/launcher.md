# Launcher guide

[Install the launcher](../README.md#quick-start) to use `llm-recipes` from any directory. From the development checkout, run the equivalent `python3 scripts/launch.py` commands below from the repository root using Python 3.14 or later and `sudo docker`. Build the image and prepare models following the selected recipe's `setup.md`.

## Recipes and instances

A recipe defines a prepared model/server setup. An instance is one launch of that recipe. The API-server adapter controls startup; the inference engine performs inference. Supported combinations are `tabbyapi` / `exllamav3`, `strata` / `strata`, and `comfyui` / `comfyui`.

```bash
recipe=tabbyapi-qwen3.8-27b-exl3
llm-recipes list
llm-recipes start "$recipe" --detach
llm-recipes ps
llm-recipes status "$recipe"
llm-recipes logs "$recipe" --follow
llm-recipes stop "$recipe"
```

`list` shows the selected engine release and exact Docker image for each recipe, including locally adopted upgrades. The columns align on wide terminals. Smaller terminals show one block per recipe with the full image reference. The list reads the recipe selections without querying Docker.

Set `recipe` to the identifier of your prepared model from `llm-recipes list`. Without `--name`, the recipe identifier becomes the instance name. Names contain up to 160 lowercase letters, digits, dots, dashes, or underscores and start with a letter or digit. Distinct instances require distinct names and available host ports. Docker reports name or port conflicts.

`ps` discovers running instances through Docker labels. `status` reports container state; use the recipe's readiness endpoint or status page to confirm the model has loaded. `status`, `logs`, and `stop` select an instance independently of recipe discovery.

`status <instance> --json` returns `{"instance": "...", "status": "<container-state>"}`.
A successful query with no matching container returns `"status": "not-found"`; both cases
exit with code 0. Docker or authentication failures return `"status": "error"` with an
`error` message and exit code 1. Invalid command arguments exit with code 2.

## Recipe identifiers

The [catalog](../README.md#recipes) lists service-first recipe IDs. The launcher accepts these historical aliases as recipe operands:

| Historical alias | Canonical recipe ID |
|---|---|
| `qwen3.8-27b-exl3` | `tabbyapi-qwen3.8-27b-exl3` |
| `qwen3.8-flash-next-gguf-ista-iq3-xxs` | `strata-qwen3.8-flash-next-ista-iq3-xxs` |
| `qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs` | `strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs` |
| `qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs` | `strata-qwen3.8-flash-next-unsloth-ud-iq4-xs` |
| `qwen3.8-27b-exl3-rx-9070-xt-16-gb-vram` | `tabbyapi-qwen3.8-27b-exl3` |
| `qwen3.8-flash-next-gguf-ista-iq3-xxs-rx-9070-xt-16-gb-vram` | `strata-qwen3.8-flash-next-ista-iq3-xxs` |
| `qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs-rx-9070-xt-16-gb-vram` | `strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs` |

An alias selects `<data home>/recipes/<canonical-recipe-id>/`. The launcher neither looks in the historical directory nor renames local files. Catalog entries and default instance names use the canonical ID; explicit instance names, `status`, `logs`, `stop`, and `session` use the exact instance name.

## Build a standalone runtime

Build a runtime without selecting a recipe, reading a model directory, or probing a GPU. The result is an immutable Docker image ID, not a release selection. It does not replace a recipe's image tag, verify model compatibility, prepare weights, or start a service.

Use the exact Git checkout that supplied the installed launcher. An installed prefix must name the clean source commit, checkout and trial registry in its `app/VERSION`; reinstall it from that checkout if the stamp does not match. For a checkout-only build, run `.venv/bin/python scripts/launch.py` in place of `llm-recipes` and use a prefix without an installed `app`. All jobs and approvals are scoped to their source and prefix. An installed `llm-recipes` defaults to its own prefix; the checkout entry point uses `LLM_RECIPES_RUNTIME` or `~/.llm-recipes`.

Set `source` and `prefix` to the source checkout and installation prefix. Preview an exact tracked release offline, or use the family base with `--release default`. Release IDs are directory names under `runtimes/<family>/releases/`, not upstream version guesses. Families are `strata`, `exllamav3-tabbyapi`, and `comfyui`.

```bash
source=/path/to/llm-recipes-checkout
prefix="$HOME/.llm-recipes"
llm-recipes build-runtime --source "$source" --prefix "$prefix" \
  plan strata --release v0.2.21 --max-jobs 2 > runtime-plan.json
llm-recipes build-runtime --source "$source" --prefix "$prefix" review runtime-plan.json
```

For upstream lookup, explicitly select the baseline with `--variant default` or a tracked release ID:

```bash
llm-recipes build-runtime --source "$source" --prefix "$prefix" \
  plan exllamav3-tabbyapi --latest --variant default --pytorch current > runtime-plan.json
llm-recipes build-runtime --source "$source" --prefix "$prefix" review runtime-plan.json
```

Latest lookup tries stable versions in descending order, skipping only sources that the relevant layout or dependency checks positively reject. Network, malformed metadata, and unclassified dependency resolver failures stop lookup. Strata checks its source layout and build options without using model-specific draft requirements. ExLlamaV3 holds TabbyAPI and its baseline Python minor; `--pytorch current` also holds the Torch version, while `--rocm X.Y.Z` or `--pytorch X.Y.Z` restricts the matching AMD stack. ComfyUI holds its baseline AMD stack and uses a temporary `uv` workspace if its wheel pins need resolving.

ExLlamaV3 lookup validates the archive and checks build, project, and optional requirements before classifying Python or Torch compatibility. A package requirement can be a bare name or use comma-separated `<`, `<=`, `==`, `!=`, `>=`, or `>` comparisons against versions with one to three numeric components. A single `platform_system ==` or `!=` marker with a quoted `Linux`, `Windows`, or `Darwin` is supported; the default Torch requirement must be unconditional. Extras on requirement names, direct URLs, and other specifier or marker forms stop lookup, as do malformed or dynamic metadata, corrupt archives, and Python constraints that need an unknown patch version. Lookup does not execute upstream code or prove that the wheel compiles.

The plan is read-only apart from the shell's output redirection. Its review shows the checkout, release and baseline, source pins, base digest, held components, and build requirements. Builds need Docker on Linux/amd64, a current sudo ticket, network access to fetch pinned inputs, and RAM and disk for the build. `--max-jobs` limits compiler parallelism where supported; the preview does not estimate memory or disk usage. Copy `plan_sha256` from `review` so approval fails if a different preview is at the same path:

```bash
plan_sha256='paste the plan_sha256 printed by review'
sudo -v
llm-recipes build-runtime --source "$source" --prefix "$prefix" \
  apply runtime-plan.json --plan-sha256 "$plan_sha256" --yes
```

`apply` prints a job ID to stderr before starting and returns a JSON result with `image_id` on success. Use the reported job ID for the commands below. The status includes the attempt log path. These commands do not resolve upstream again.

```bash
job=0123456789abcdef0123456789abcdef  # replace with the reported job ID
llm-recipes build-runtime --source "$source" --prefix "$prefix" status "$job"
llm-recipes build-runtime --source "$source" --prefix "$prefix" cancel "$job"
llm-recipes build-runtime --source "$source" --prefix "$prefix" reconcile "$job"
llm-recipes build-runtime --source "$source" --prefix "$prefix" retry "$job"
```

Jobs live under `<runtime prefix>/operations/runtime-build/<job>/`. `plan.json` records the approved bytes and scope; `record.json` records the current attempt and its result. Attempts retain their own plain logs and exit evidence. `cancel` or Ctrl+C in the foreground requests that the owned Docker client stop; it does not prune Docker resources or promise that daemon-side cache work has stopped. If the frontend exits, `reconcile` requires the execution lease to be free and checks durable client exit and image ownership evidence. Proven failures and cancellations can be reconciled after checkout or installation drift. Missing evidence leaves the job unreconciled, not retryable. Retry accepts approved, failed or cancelled jobs and uses the same plan with a fresh attempt ID; it refuses stale checkout, installation or build inputs. No standalone attempt tags or retags an image. An untagged image can be removed by Docker pruning; recorded provenance does not guarantee the image is still present.

Builds that install APT packages refresh the official repositories for the base distribution on every attempt. A retry keeps the approved Dockerfile, base digest, and source pins, but the live repositories may return newer package versions. Identify the actual result by its immutable image ID; see the [Strata guide](runtimes/strata.md#build-and-check) for its installed-package inventory.

### Verify a build for one recipe

With a matching installation, a successful job prints a `runtime-trial` command on stderr without changing the JSON result. Replace `RECIPE` with one canonical recipe ID from `llm-recipes list` and `DATA_ROOT` with the model data directory to verify. Use the installed executable at the prefix named in the command. For a checkout-only build, install the same clean checkout into that prefix, then run the printed scoped `build-runtime status` command to get the handoff. The trial binds the installed snapshot, Git registry, reviewed build closure and immutable image ID to the selected recipe, its model lock and launch defaults, and the data root.

An updated or reinstalled launcher at the same prefix, checkout, and Git registry can verify the existing image without rebuilding it. Run `build-runtime status` again and use the handoff with `--verification-stamp` for that installation. Set `DATA_ROOT` to its absolute path with symlinks resolved. If a checkout-only build was attached before a same-commit reinstall, open **Runtimes → Build jobs** and select a recipe to review fresh verification. The trial checks the approved Git build inputs and Docker attempt labels, then tests the recorded immutable image against the current installation and selected recipe. It does not reuse smoke evidence from a different installation. If the image has been pruned, the trial stops instead of pulling a replacement or starting a build.

For example, to verify a Strata build with the family base selected:

```bash
recipe=strata-qwen3.8-flash-next-unsloth-ud-iq4-xs
models=/path/to/data-root
"$prefix/bin/llm-recipes" runtime-trial --source "$source" --prefix "$prefix" \
  --candidate default --job "$job" --recipe "$recipe" --models "$models" attach
```

Attach checks the image and runs the recipe's local preparation and model smoke test with its configured features. Use a free GPU and the recipe's prepared or locally restored model sources. A build can verify for one recipe and fail for another; each attachment has its own worktree and acceptance evidence. If verification fails, run the printed `resume` command with the same scope after correcting the reported problem. Resume neither queries upstream nor builds or looks up a candidate image tag.

Use the printed `adopt` command only after verification passes. It selects the verified runtime and image for that canonical installed recipe without replacing the recipe's configuration or creating a tag or Git commit, or publishing a branch. The printed `rollback` command restores the recorded prior runtime and image for that recipe under the same scope. Stop containers using the trial before rolling back. Rollback retains the standalone image, trial and preparation artifacts; it does not build an image, resolve a release, or affect other recipes.

### Recipe builder provenance

The recipe builder snapshots the selected release's build inputs and checks their contents and permissions before and after building. It obtains the immutable image ID from Docker's build result and publishes the requested tag only after input and image verification. The optional GPU image check is explicit and separate.

Builds targeting the same image are serialized within the application prefix, including Docker Hub aliases and implicit `latest` tags. A shared installation lock protects the snapshot from installer activation and local-selection updates. Successful recipe builds store JSON provenance under `<runtime prefix>/builds/`. Interrupted or rejected recipe builds can retain isolated `llm-recipes-build:*` tags; these are not evidence of completed recipe preparation.

## Upgrade a container runtime

The upgrader supports Strata, ExLlamaV3, and [ComfyUI](../recipes/comfyui/setup.md#test-a-runtime-upgrade). Run it from the main checkout with the GPU free. For Strata and ExLlamaV3, a runtime ID selects the installed model recipes under `LLM_RECIPES_HOME` (default `~/llm-recipes`); a supported recipe ID from `llm-recipes list` selects one recipe. Recipes present only in the catalog are skipped in runtime mode.

```bash
python3 scripts/upgrade_runtime.py strata
```

For Strata and ExLlamaV3, a fresh trial selects the latest stable upstream engine release and the newest matching Linux/amd64 ROCm image. ExLlamaV3 uses the newest matching PyTorch release for the runtime's supported Python minor and keeps the recipe's TabbyAPI revision. Strata uses the Ubuntu ROCm dev image and its distribution Python. The command prints the resolved source revisions, AMD tag, digest and candidate key.

| Option | Use |
|---|---|
| `--release vX.Y.Z` | Pin the upstream engine tag. |
| `--rocm X.Y.Z` | Pin the AMD stack version. |
| `--pytorch X.Y.Z` or `--pytorch current` | Pin PyTorch or keep the recipe's version when testing ExLlamaV3. |
| `--prepare-only` | Write the candidate checkout and locks without Docker or weights. |
| `--image-only` | Build or reuse the image and check image and GPU startup without preparing or loading a model. |
| `--verify` | Rehash reusable serving artifacts and published weights. |
| `--allow-copy` | Permit a full payload copy if a hard link and a reflink are both unavailable. |

The upgrader verifies one image per compatible build lock. The image check is the same as `build_runtime.py --check`: it tests image and GPU startup without loading a model. For Strata and ExLlamaV3, model preparation runs with networking disabled, reuses compatible serving files, and rebuilds only from verified local inputs. If files are missing or damaged, follow the printed preparation command. Move damaged files aside before repairing them; do not edit a shared payload in place.

For Strata and ExLlamaV3, the upgrader starts and stops each candidate recipe in turn. It uses the recipe's normal launch settings and sends one short text request to confirm that the expected model loads and generates. It never replaces a running server. Server logs are under `<data root>/logs/model-smoke-<runtime>-<key>/<recipe>/`. This check does not measure performance or exercise image inputs, draft acceptance, or long prompts.

To retry, copy the resume command printed by the upgrader. It includes the candidate key and uses the recorded recipe list even if the installed recipes change.

Once every recipe passes, the upgrader prints separate commands to adopt or discard the trial. Choose one; neither runs automatically. Adoption requires a matching image ID, recipe configuration, and preparation receipts. On failure the upgrader prints resume and discard commands instead. A trial staged with `--prepare-only` or `--image-only` must pass model smoke tests before it can be adopted.

For Strata and ExLlamaV3, the optional baseline command for each recipe uses the verified candidate image. Run baselines separately when you want to compare performance, drafting, vision, or long-context behavior. They are not required for adoption.

Adoption changes only the installed recipe’s runtime. The installed manifest, native settings, model and workflow locks, port, and feature defaults still apply. Pass a recipe ID to adopt for that recipe only, or a runtime family to adopt for the recipe group in the trial. Readiness, Prepare, and Start use the verified release and immutable image ID at the data root used for the trial. A changed or missing receipt, source, or image blocks the operation; a tag cannot replace a verified image. Preview preparation again after changing the selection.

The verified runtime initially uses code in the trial worktree. After merging the adoption branch, stop running recipes and reinstall from the updated main checkout. Remove a trial worktree only after installation reports `promoted <release> from <worktree> to the installed snapshot` for that exact worktree and every recipe using it. A message for an older or different worktree does not release the active one. Promotion keeps the image ID and rollback history; keep the image and versioned preparation files. If the snapshot cannot retain the recorded inputs, the installer refuses to activate it.

Use `--delete <key>` to restore the recorded predecessor. For a multi-recipe trial, a recipe ID rolls back only that recipe and keeps the trial files. Use the runtime family to discard the whole trial; stop its containers before discarding. Rollback validates the predecessor without resolving upstream or rebuilding. If the published reference is a tag, the launcher keeps the recorded predecessor image ID pinned even if the tag moves. If a published manifest still selects the trial release, rollback retains that release’s artifacts. Neither adoption nor deletion removes published weights or another preparation’s hard-linked payloads.

Path-only local selections cannot be verified. Preserve the selection file from `<runtime prefix>/selections/` outside that directory before explicitly returning to the published pin; rerun model smoke verification to adopt again. Use `upgrade_runtime.py` to verify and adopt Strata trials.

## Diagnose a recipe

```bash
llm-recipes doctor tabbyapi-qwen3.8-27b-exl3
```

`doctor` reads the recipe defaults and reports `PASS`, `WARN`, `FAIL`, or `SKIP` for:

- Docker daemon access and local image availability.
- AMD character devices (`/dev/kfd` and `/dev/dri/renderD*`).
- Native model paths and API port, plus the checked-in Pi model metadata.
- Preparation receipts, required artifacts, and Strata shard sizes.
- For ComfyUI, the smoke graph's checkpoint lock and the optional checkpoint's presence and size.

It returns 1 if a check fails and 0 otherwise; warnings require review. Docker inspection uses `sudo -n` with a 15-second timeout per command. Start, lifecycle, and instance-list commands request sudo credentials at startup. `doctor` stays noninteractive; run `llm-recipes authenticate` first if its Docker checks report an authentication failure. TabbyAPI configuration inspection needs PyYAML; use `.venv/bin/python` after [development setup](project-instructions.md#development-dependencies-and-checks) if the host Python lacks it.

The command creates no directories, downloads nothing, and starts no containers. It checks recipe defaults, not a running instance or launch overrides. It does not inspect your installed Pi settings, rehash weights, verify the image's embedded build lock, execute GPU kernels, or estimate whether the model fits memory. Follow the runtime image check and recipe generation checks for workstation validation.

## Check readiness before starting

```bash
llm-recipes readiness tabbyapi-qwen3.8-27b-exl3
llm-recipes readiness tabbyapi-qwen3.8-27b-exl3 --draft off --vision off --json
```

`readiness` inspects the selected runtime, local image, host prerequisites, configuration, and prepared artifacts. It accepts `--models`, `--runtime-image`, `--context`, `--draft`, and `--vision`; explicit options describe the intended launch rather than changing recipe defaults. ComfyUI rejects text-generation overrides.

| State | Meaning |
| --- | --- |
| `ready` | Required preflight checks passed; optional warnings remain visible. |
| `needs-preparation` | An image or required model preparation is missing or invalid. |
| `blocked` | A known host, runtime, or configuration problem prevents starting. |
| `unknown` | A required check could not complete, for example because Docker access failed. |

Known blockers take precedence over unknown checks, which take precedence over missing preparation. Every finding remains in the report regardless of the aggregate state. ComfyUI's optional smoke workflow and checkpoint findings do not block service startup.

The command is read-only and noninteractive. It returns 0 when ready, 1 otherwise, and 2 for invalid arguments. `--json` returns a versioned object containing the state, effective model requirements, data root, image, observation timestamps, and all findings with their scope, required status, and separate action identifiers. Action identifiers describe the required follow-up; they are not shell commands.

CLI and TUI starts perform fresh readiness checks before creating runtime directories or starting a container. Starting requires prepared artifacts and never downloads models, builds images, or repairs preparation. The TUI's cached table state cannot authorize a start. Dry runs print the launch command without readiness probes or directory creation. Docker remains the final authority for name and port conflicts.

The CLI, dashboard, and baseline runner create a container on a local Docker Unix socket before starting it by its full container ID. They use only an image already present on that daemon. If a launch is interrupted between creation and startup, `sudo docker ps --all` can show a container in the `Created` state. Check its full ID and mounts on the launch daemon before removing it with `docker container rm`; do not force-remove a running container.

The launcher retains the Unix endpoint and daemon identity before requesting creation. Trial rollback checks mounts on the current daemon and on recorded daemons, including stopped containers. Switching Docker contexts does not make mounts on the previously used daemon disappear from this check. If a recorded daemon is unavailable or has changed identity, rollback refuses to remove files. Restore access to that daemon to retry.

An interrupted or unverified Docker creation also leaves a record under `<runtime-prefix>/serving-engines`. It does not prevent another launch on the same daemon, but unsafe trial cleanup remains blocked: a missing container on the current daemon does not establish what another daemon may have created.

```bash
llm-recipes jobs --serving
llm-recipes recover <creation-id> --serving
```

`jobs --serving` is read-only. `recover --serving` checks the daemon and requires exactly one container with the recorded creation label and a verified full ID. It retires the record without starting, stopping, or removing the container. If the evidence is missing or ambiguous, recovery returns 1 and keeps the record; authenticate separately with `llm-recipes authenticate` if Docker access expired. Both commands accept `--json`.

If Docker definitively rejected the create request (for example, with a container-name conflict), use `llm-recipes recover <creation-id> --serving --confirm-not-created`. The recorded daemon must still be reachable and have no container with the creation label. Do not use this option after a timeout or interruption when the create outcome is unknown.

Readiness is not a guarantee that the model fits memory or serves requests. Checks do not execute GPU kernels, verify embedded image build locks, or rehash weights. Use the instance's readiness endpoint to distinguish model loading from a usable service. Coloured status labels remain readable without colour; redirected output and JSON contain no added ANSI formatting.

## Prepare without starting

```bash
llm-recipes prepare tabbyapi-qwen3.8-27b-exl3 --dry-run
llm-recipes prepare tabbyapi-qwen3.8-27b-exl3 --yes
llm-recipes prepare comfyui --workflow trellis2 --dry-run
llm-recipes prepare comfyui --smoke --yes
llm-recipes jobs
llm-recipes cancel <job-id>
llm-recipes recover <job-id>
```

`prepare` previews the exact selection and stages, including network and GPU use and available disk estimates. A noninteractive run requires `--yes`; a dry run never executes the plan. Use the same root and effective options as for `readiness`. A missing buildable image is built from the selected lock; an unknown image override is not substituted. Workflow and smoke assets are separate from preparing the ComfyUI service image. Use `authenticate` from an interactive terminal if Docker access has expired.

Each job retains per-stage plain logs at the directory shown by `jobs`. `cancel` requests cancellation; `jobs <job-id>` distinguishes a confirmed stop from an unresolved operation. `recover` checks interrupted execution and leaves partial artifacts available for safe reuse; preview `prepare` again to retry. Recovery never starts a service or certifies an interrupted stage's artifacts. `prepare --json`, `jobs --json`, and `recover --json` emit structured output without progress escape codes. Preparation returns 0 on success or no missing artifacts, 1 when blocked or execution fails, and 130 on cancellation or interruption.

Direct EXL3 and Strata preparation commands also hold an exclusive data-root lock. If a Docker client exits while its container continues, the data root stays blocked for conflicting launcher operations. Use `llm-recipes recover <operation-id> --direct --models <data-root>` after the container has stopped. Recovery checks the recorded Docker daemon and removes only the stopped container owned by the operation; it does not stop a live container or remove prepared data.

## Remove recipe data and clean selected artifacts

Run `llm-recipes remove <recipe> --dry-run` to inspect the data root, recipe artifacts, registered external outputs, and shared resources that stay. Use `--models` to select another root and `--json` for scripting. This inventory does not delete anything or certify that deletion is safe. Review the listed user-data paths and blockers. The preview reports the bytes in scope and the estimated reclaimable bytes; files with other hard links are not counted as reclaimable.

Shared source bundles at `<data-root>/models/<model-id>` are not recipe outputs. The `models` directory name is reserved in output paths, including paths outside the active data root. An enclosing output cannot be removed if it contains a `models` directory with a model-ID subdirectory, even when that data root has not been used by the launcher. Use a separate location such as `logs/` or `baselines/` for deletable output.

Run `llm-recipes clean <recipe> --artifacts baselines logs --dry-run` to inspect selected categories only. The categories are `models`, `logs`, `baselines`, `backups`, and `jobs`. `models` includes the entire recipe data tree, including any user data. `baselines` includes logs bundled inside baseline runs; `logs` selects independently registered log directories. The preview lists excluded artifacts separately and reports overlaps with excluded paths as blockers.

`--yes` authorizes deletion of the recipe scope; `--yes` and `--dry-run` are mutually exclusive. A confirmed run revalidates its plan under writer locks, checks actual Docker mounts (including stopped containers), and journals deletion before detaching any path. Stop and remove containers that mount the scope, and ensure no unmanaged process can write there. Recipe-owned user data additionally requires `--yes-user-data`; keeping it is a selective clean rather than a completed removal. Shared model bundles, projectors, and caches stay even when the last recipe using them is removed.

An interrupted operation returns 1 and names its journal ID. Use `llm-recipes recover <operation-id> --removal --models <data-root>` to finish the saved deletion scope and categories without widening the operation. Unresolved journals block managed start, install, upgrade, and preparation. An unsupported or legacy journal must be finished with compatible software or manually reconciled after reviewing its scope; do not delete its evidence or staging to bypass a blocker. Removal and cleaning return 0 when the scope is gone, 1 when execution failed or needs reconciliation, and 2 for a usage error such as a missing confirmation flag. `remove --json`, `clean --json`, and `recover --json` emit structured output: a preview reports `"state": "preview"`, an applied run reports `"removed"` or `"cleaned"`, and a failed run reports `"needs-recovery"` with the operation ID when a deletion journal is active, or `"failed"` when execution fails without a journal.

The launcher records ownership before writing to a new log or baseline output directory. Existing nonempty logs without an ownership record are treated as ambiguous: a subsequent launch does not prove that all historical contents belong to its recipe.

New managed model, output, and ownership-record directories are not group- or world-writable, even under a shared-write umask. The preview flags existing directories that permit uncoordinated writes; it never changes their permissions.

Surviving symlinks in managed model and recipe trees, projectors, ComfyUI backups, and trial data that pass through the removal scope block deletion. Restore the consumer from its independently locked shared source before retrying. The launcher does not follow ambiguous paths to delete or materialize payloads.

## Foreground and background execution

| Command | Behavior | Ctrl+C |
| --- | --- | --- |
| `start <recipe>` | Runs attached to the server | Stops the server |
| `start <recipe> --detach` | Returns to the shell after starting the container | The server runs independently |
| `logs <instance> --follow` | Streams container console output | Ends log following; the server keeps running |

Use `stop <instance>` to stop a background server. Rerun its start command to restart it. Containers are removed on exit; mounted model files, caches, and file logs remain on the host.

When Pi is installed, a successful CLI or TUI start registers the model with its effective port, context and vision support. See [Pi configuration](clients/pi.md#configure-a-recipe).

## Launch options

Explicit CLI options override the recipe's launch defaults.

| Option | Default | Purpose |
| --- | --- | --- |
| `--name NAME` | Recipe identifier | Instance name |
| `--models DIRECTORY` | `LLM_RECIPES_HOME` or `~/llm-recipes` | Models root |
| `--logs DIRECTORY` | `<models root>/logs/<instance>` | Persistent server file logs |
| `--port PORT` | Manifest port | Host loopback port; update the client's API address when changed |
| `--context TOKENS` | Manifest context | Context capacity |
| `--draft on\|off` | Manifest drafting setting | Configured speculative decoding |
| `--vision on\|off\|cpu` | Manifest vision setting | TabbyAPI: `on/off` GPU vision; Strata: `cpu/off` CPU vision |
| `--api-monitor` | Recipe setting (off in the supplied recipes) | Enable the Strata request monitor at `/api-monitor` for this instance. It holds the last 100 requests’ prompts and answers in memory. |
| `--detach` | Off | Background execution |
| `--dry-run` | Off | Print the command without creating directories or accessing GPU devices |

The text-generation adapters accept contexts of at least 1,024 tokens in multiples of 256, up to nine digits. Model and memory limits still determine usable context. GPU device group IDs are resolved at actual startup; dry runs omit them.

ComfyUI starts without a prepared model and rejects context, drafting, vision, and API request monitor options. Its published address opens the browser app instead of a `/v1` endpoint.

Run `python3 scripts/launch.py start --help` (or `llm-recipes start --help`) for CLI help.

## Persistent logs

The default directory is `<models root>/logs/<instance>`. The launcher takes the root from `--models` when supplied, then `LLM_RECIPES_HOME`, then `~/llm-recipes`. Use `--logs` to choose another location, including an existing log directory.

`logs --follow` reads console output while the container exists. After it exits, read the files in the host log directory. Server-specific filenames, rotation, and retention are documented in the [runtime guides](#shared-runtimes).

After Docker confirms the container, the launcher, dashboard, and baseline runner record its ID, image, effective launch options, configuration hashes, and host facts in `facts.json`. A rejected start preserves the previous file. An ordinary launch warns if facts cannot be written. A baseline run reports the failure and attempts to stop its own container. `run_baseline.py session <instance>` and `run_baseline.py import` read it; the [session report](baseline.md#report-a-coding-session) uses it to seed experiment profiles.

Queries (`list`, `ps`, `status`, `readiness`) accept `--json` for machine-readable output. For the scripts that print copyable follow-up commands, see the [command catalog](project-instructions.md#commands-suggested-by-scripts).

### Terminal dashboard

After installation, run `llm-recipes tui`. It asks for Docker credentials before opening. Use **Add recipes** on **Recipes** to select entries from the bundled catalog. Review and approve **Prepare**, then open **Configure launch** and select **Start**.

**My recipes** starts empty. **Add recipes** can suggest recipes with prepared data or verified selections, but it does not enroll them. Use search, the engine filter, or **Show archived** to browse the catalog. **Save selection** changes only membership; **Refresh catalog** reads the installed snapshot without checking upstream. The selection survives reinstalling at the same runtime prefix. Missing or invalid members remain visible as **Unavailable**.

On **Recipes**, the dashboard checks readiness only for available members. Select a recipe to see its next action. Use **Readiness** or **Enter** for the complete report, including the exact model, warnings, observation times, and follow-up actions. **Esc** returns to the dashboard; **r** starts a fresh inspection. Docker and device observations are shared within each refresh.

**More → Remove from My recipes** hides a recipe without changing its data or selected runtime. Running instances stay visible on **Instances**. Use the catalog to access **Clean artifacts…** or **Remove data…** for a recipe outside your library.

![Recipes tab showing readiness and the selected recipe's launch action](../assets/tui/recipes.svg)

Use **Tab** and **Shift+Tab** to move between controls and **?** for shortcuts. Open **Jobs** from any dashboard tab with **j**. Select a row and choose **Open job** for its details, progress, logs, or recovery actions. The list is independent of **My recipes**. **Esc** goes back without cancelling work.

Use **Archive…** to hide finished jobs without removing records. **Show archived** makes them visible again; clear their checks in **Archive…** to restore them. Active or unresolved jobs remain visible. Check individual jobs or use **Check finished**, then choose **Clean up…** to preview a group. Stop outside writers before confirming.

- **Clear history** can remove completed recipe preparation records with their verified logs and exit receipts, independent finished pinned-runtime records, or a successful build's verified log. It keeps the build record and evidence needed for retry, publication, adoption and rollback. Archive protected rows instead.
- **Remove leftovers** targets copied build contexts with ownership receipts. Unknown files and staging needed for recovery are not eligible.
- **Discard unused candidate** targets the exact untagged image on its recorded Docker daemon. For a finished test batch, the preview also lists the generated trial worktrees, Git metadata and trial records it will remove. You cannot resume those trials. The build approval, test results, receipts, logs and model outputs stay in place. Docker layer savings are unknown.

Disposal checks installed recipes, current and previous selections, jobs, Git worktrees and Docker consumers, including stopped containers and mounts. Missing ownership evidence, a modified worktree, an unresolved operation or an unknown consumer blocks disposal. Resolve an interrupted deletion before installing a snapshot that refers to its image. Reopen **Clean up…** to resume the same group. **Skip all untouched pending targets** keeps the pending targets without deleting them. It is unavailable if cleanup might already have started on those targets.

Before choosing **Confirm exclusive disposal**, confirm there are no manual image ID references or references outside the reviewed installation and Git registry. Stop outside writers that can create references, containers, tags, or digests. Docker does not make the checks atomic with image deletion. Confirmation and recovery recheck the exact image and never force deletion or prune parent images.

![Jobs showing candidate build and test, pinned runtime, and recipe preparation rows](../assets/tui/jobs.svg)

Select **Prepare** (or press **p**) on Recipes. If **Prepare** is not the next action, find it under **More**. Choose the data root and, for text-generation recipes, drafting and vision. These settings start from the recipe defaults and do not carry over to Configure launch. For ComfyUI, select the service image, smoke assets, or a workflow. The initial preview uses the defaults and shows the effective data root, release, image, and stages. Choose **Preview** again after editing an input. Choose **Prepare** to approve the displayed plan; it does not start a service. Changing an input requires a fresh preview and approval. **Authenticate** refreshes sudo access without previewing or running anything; choose **Preview** again afterward. Choose **Hide progress** to return to the dashboard without cancelling preparation. **View job** opens its exact row in Jobs as soon as the job has an ID. The dashboard cannot quit while it owns active work. After a confirmed failure or cancellation, choose **Review retry…** in the job to preview the saved recipe and data root again. It does not start a new job until you approve.

Recipe preparation records the image and artifact stages in one job. It reuses a verified matching image or supplies a missing declared tag through the reviewed local Docker Unix socket. It stops if it cannot confirm the daemon, tag, or immutable image. Managed builds under the same user account coordinate across installation prefixes. Keep other accounts, older versions of the tool, and raw Docker commands from writing the tag during preparation. Preparation never substitutes a candidate for a missing adopted image.

![Preparation plan in the terminal dashboard](../assets/tui/preparation.svg)

Select **Configure launch** (or press **s**) on Recipes. **More** also lists this action. The form starts with the recipe defaults, independently of Prepare. Press **Enter** on **Start** to accept them, or use **Tab** and **Shift+Tab** to edit the instance name, context, drafting, vision, and host port. Type a value in **Context tokens**. Click its arrow or press **Down** to choose a preset from 32,768 to 262,144 in steps of 32,768. Strata recipes also offer an **Enable API request monitor** checkbox. The form shows the effective data root and release, the API address, and the log directory. **Start** checks readiness afresh and starts the service without building or preparing anything. **Reset defaults** restores the form, and **Esc** cancels before launch. Overrides apply to this instance.

The ComfyUI form shows only the instance name and port, with a preview of its browser address.
The [Radiance](runtimes/radiance.md) form offers instance name, context, and port only. Its recipe uses a pinned image and shared `.rad` file; drafting and vision are off, and no Pi preset is generated.

If readiness or Docker rejects the start, the form keeps your values and shows the error. After Docker accepts it, the dashboard switches to Instances and selects the new instance when it appears. The status shows its API address while the model loads. Select a running instance and open its dashboard link. Strata opens its web app with the Monitor tab, and TabbyAPI opens its status page. Choose **Logs** or press **l** to open the stream. Choose **Pause follow** to read earlier lines, **Follow latest** to jump to the end, and **Esc** to close. Choose **Stop** or press **x** to stop the selected instance. Press **r** to refresh or **q** to quit. Closing the dashboard leaves running instances active.

![Terminal dashboard Instances tab with an example coding server](../assets/tui/dashboard.svg)

**Runtimes** shows one row per runtime family. **In use** shows the version selected by **My recipes**, not the newest upstream release or the version running in a container. If recipes use different pins, the row shows how many versions they use. **Not in use** means no recipe in your library uses that family.

**Target** identifies the exact version for the selected family's actions. The dashboard prefers the highest numbered bundled pin used by your library. If none is in use, it selects the highest numbered bundled release, or the family base when no release is available. **Versions…** lists the family's pins and the recipes using each one. Choose **Set target** to change the baseline without switching any recipe. **Inspect image** checks the displayed tag on the local Docker daemon. Browsing does not contact upstream or require a checkout or model data.

Expand **Build source** to inspect or edit the checkout recorded by the installer, runtime family or baseline. When running directly from source, the checkout defaults to the current repository. The build preview checks it against the installation.

Choose **Prepare pinned…** to review the installed release, declared tag, Docker daemon, and publication plan without choosing a recipe, a source checkout, or model data. Preparation reuses a verified matching image or publishes a missing declared tag. It does not replace conflicting or uncertain images. Publishing a missing tag requires direct access to the reviewed local Docker Unix socket. If that access is unavailable, preparation stops before building rather than switching daemons. The separate model-free device check also requires direct socket access and does not qualify an image for a recipe.

From **Runtimes** or a successful candidate's build job, choose **Check runtime…**. Review the immutable image and Docker daemon, then choose **Run check**. The probe uses a GPU without fetching or mounting model data. A passing probe is not recipe verification.

1. Select a family and choose **Build latest…** to resolve the latest compatible stable release using the displayed target as a baseline. **Build pinned…** uses the exact target without an upstream lookup. The family base is a fixed configuration, not a request for the latest version. Radiance supports pinned preparation only.
2. Review the resolved candidate and requirements. Expand **Build details and pins** for the full plan. Choose **Build only** to approve one untagged image without model data, a GPU check or a change to a recipe's selected runtime. To include recipe tests in the same approval, select the recipes before approving.
3. Choose **View build job** to select this build in **Jobs**. Open the job to inspect its immutable image ID and log. **Cancel job** requests cancellation; **Reconcile** checks an interrupted attempt for durable completion evidence. **Retry build** runs another attempt from the saved approval after a confirmed failure or cancellation. It does not look up releases or start tests.

![Runtime families, versions in use, recipe counts and the selected build target](../assets/tui/runtime-build-setup.svg)

![Runtime build review with the resolved candidate and separate approval action](../assets/tui/runtime-build-review.svg)

#### Test a candidate against selected recipes

In the build review, select compatible members of **My recipes**. No recipe starts selected. **Browse other recipes…** and **Show archived** let you add one-off targets without changing membership. Changing the data root or selection recalculates prerequisites and invalidates the previous review. Check the shared download total, conversions and GPU tests. **Recheck** repeats the inspection.

The review can include missing locked Strata MTP tensors and CPU projectors, EXL3 sources for local conversion, or the ComfyUI smoke checkpoint. The job can skip a conditional MTP download when the candidate's converter and tensor pins match a verified donor. It does not fetch ComfyUI workflows or inputs for disabled features.

Choose **Build & test** to approve the build and the displayed tests together. Tests run sequentially against one image. They never adopt a runtime or start a persistent service. Choose **Hide progress** to leave approved work running. The combined row in **Jobs** shows progress and opens the saved results.

To reuse an image, choose **Test existing image…** in **Runtimes** and select a successful build. **New tests…** starts another selection on the same image and data root. **Revise tests…** replaces pending targets only after approval. **Review failed** limits the review to confirmed failures. Choose **Test** to approve without rebuilding. For a current pass, select the verified recipe and choose **Use for this recipe…** to review adoption separately.

After reinstalling the launcher from the same clean checkout, use **Revise tests…** to review an unrun batch against the current installation. Approval archives the old batch and keeps the same build image and data root. A batch with test outcomes from another installation is not replaceable. Reconcile any outstanding execution before revising tests.

Use **Reconcile** after an interruption to restore an unstarted test or recover a recorded outcome without running tests. If the evidence is inconclusive, the job stays unresolved. **Authenticate** refreshes credentials without running tests; review unapproved work again afterward.

#### Recover an earlier single-recipe trial

Open the build in **Jobs** and choose **Earlier trial recovery…**. **Image built** confirms only the image. The trial section shows verification for the selected recipe and data root. Choose **Change** beside **Data root** to edit the path, then press **Enter**. Expand **Verification details** for paths and diagnostics, or open **Build log** for the build output.

1. Choose **Review preparation** if the check reports missing inputs. The preview targets the installed recipe and selected data root, not the candidate. Review the plan and approve **Prepare**. Return to the job to recheck those inputs. **Preparation…** also opens this review from a job that offers **Verify recipe**, **Verify existing image**, or **Resume verification**.
2. Choose **Verify recipe**, **Verify existing image**, or **Resume verification**, then **Run verification**. Verification prepares candidate artifacts from local inputs and runs a GPU smoke test. The dashboard shows live output and stays open until the process exits. Choose **Authenticate** from the review if sudo credentials need renewal. After a failure, read the output and return to the job for a fresh check before retrying.
3. Choose **Use for this recipe**, then **Confirm adoption** to switch that recipe's local runtime. Verification alone never adopts the candidate. Adoption does not launch an instance or change other recipes.

![Completed runtime build showing a missing recipe prerequisite](../assets/tui/runtime-trial.svg)

When the launcher has changed within the same installation scope, choose **Verify existing image**. Review the exact image ID and launcher revision, then choose **Run verification**. This starts a separate trial with fresh smoke evidence. It does not rebuild the image or change the selected runtime.

![Verification review showing the selected build, recipe, data root, and confirmation](../assets/tui/runtime-trial-review.svg)

If the installation belongs to a different checkout or cannot be verified, the job shows **Verification blocked** rather than an empty recipe picker. Open **Verification details** for the specific mismatch. **Open build setup** carries the family, build mode, and available release selection into a fresh review; it does not build, install, or migrate anything. Confirm the resolved candidate before building: a new latest-compatible lookup can return a different release. If the check succeeds but no installed recipe uses the runtime family, use **Browse recipes**.

![Completed runtime build with verification blocked by an installation mismatch](../assets/tui/runtime-trial-blocked.svg)

On Recipes, select **More → Remove recipe…** for complete removal or **More → Clean artifacts…** for selective cleaning. The shortcuts are **R** and **c**. Both screens preview the data root, every path that would be deleted, shared resources that stay, space totals, and blockers. Nothing runs until you choose the action again to confirm it, and editing the root or the categories discards that preview. Recipe-owned user data requires its own authorization checkbox, and a clean starts only after you select the categories it covers. **Authenticate** refreshes credentials outside the worker. A pending removal journal blocks the action until **Reconcile** converges it. The screen refuses to close while an operation is running, and an interrupted run keeps its journal.

![Removal preview in the terminal dashboard](../assets/tui/removal.svg)

For development, run `.venv/bin/python scripts/tui.py` from the checkout.

## Launch manifest

The launcher discovers `recipes/*/config/launch.json`. The recipe directory supplies its identifier. ComfyUI requires only `runtime` and `port`. Text-generation recipes require all five fields:

| Field | Meaning |
| --- | --- |
| `runtime` | Directory identifier under `runtimes/`, such as `strata` or `exllamav3-tabbyapi` |
| `port` | Container API port and default host port |
| `context` | Default context capacity |
| `draft` | Default `on` or `off`; Radiance: `off` only |
| `vision` | TabbyAPI: `on/off`; Strata: `cpu/off`; Radiance: `off` |

Container recipes can select `<runtime>/releases/<build-key>` to use release-specific pins with the shared serving scripts. Installed commands honor the recipe’s [locally adopted release](#upgrade-a-container-runtime). The selected runtime's `runtime.json` defines `adapter`, `engine`, and `image`. Set `engine_version` to the engine’s reported version. Use `engine_source_version` when the source tag or distance from that tag adds detail, such as `v0.2.13 + 95 commits`. `start`, `doctor`, and `readiness` accept `--runtime-image` for a candidate image with the selected runtime lock on supported unadopted recipes. Radiance only accepts the pinned recipe image. The launcher validates the runtime identifier and serving entry point before constructing a command. The recipe's data folder is `<data home>/recipes/<recipe-id>/`, derived from the recipe folder name and not configurable. Native server settings remain recipe-local. Keep the native server port equal to the manifest port; `--port` changes only the host mapping. The [container recipe template](../templates/container/config/launch.json) selects the shared ExLlamaV3/TabbyAPI runtime.

## Shared runtimes

[ExLlamaV3 / TabbyAPI](runtimes/exllamav3-tabbyapi.md) and [Strata](runtimes/strata.md) each own a container build, dependency locks, preparation helpers, serving integration, and API checks. Multiple recipes can select one runtime while keeping their model locks, native configuration, data directories, and results independent. Select a recipe directly; model variants use separate recipe identifiers.

[ComfyUI](runtimes/comfyui.md) provides a local browser service and a native image workflow check.
[Radiance](runtimes/radiance.md) provides a pinned native text service for one AMD `gfx1201` device.

The launcher mounts the selected recipe at `/recipes/<recipe-id>`, runtime at `/runtime`, shared helpers at `/repo-scripts`, and prepared models at `/models`, all read-only. It mounts `/cache` and `/logs` writable, then calls the runtime's serving script with the adapter's options. ComfyUI also mounts its recipe's `input/`, `output/`, and `user/` folders writable.

[`scripts/launch.py`](../scripts/launch.py) handles CLI presentation. [`scripts/launcher.py`](../scripts/launcher.py) handles discovery, validation, command planning, and lifecycle operations. Docker labels record instance, recipe, runtime, API-server adapter, and engine. API-server integrations remain distinct from inference engines.

---

[All recipes](../README.md) · [Authoring](authoring.md) · [Pi setup](clients/pi.md) · [Development](project-instructions.md)
