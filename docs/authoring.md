# Adding recipes and results

Create `recipes/<service>-<model-variant>/` for a model-serving recipe, following the [recipe identity rule](#recipe-identity-and-folder-name). Copy `recipe.md` and the `NNN-YYYY-MM-DD-description/` folder from `templates/recipe/`. The importer uses the shared baseline and session summary templates directly.

```text
recipes/<service>-<model-variant>/
  recipe.md
  NNN-YYYY-MM-DD-description/
    configuration.md
    summary.md
    profile.yaml
    results.json         # Optional: baseline run data
    session-results.json # Optional: coding-session activity
```

1. Set `id` and `recipe_folder` in `profile.yaml`; the configuration title is generated from `id`. An overview in `configuration.md` is optional. Keep the generated-section markers in place.
2. Name the experiment folder `NNN-YYYY-MM-DD-description`: a three-digit sequence within the recipe, result date, and lowercase hyphen-separated workload or variant. Start at `001` and assign the next number for each new experiment, including those on the same day. Continue numbering across dates and keep assigned numbers fixed.
3. Fill in `profile.yaml` with the hardware, software, model, and effective settings used for that result, following the [profile structure](#experiment-profile). Use `null` for unknown values. Record the client in `software.harness`, the API server in `software.server`, and the inference engine in `software.engine`, with their versions or revisions.
4. Fill in `summary.md` with the workload, statistics, memory measurements, and observations. The generator owns the title line: it writes `# NNN · YYYY-MM-DD — Description` from the folder name, or from the `title` key in `profile.yaml` when you need different wording. Within the report, number sessions #1, #2, and so on. Remove unused sections.
5. Generate the configuration section using the commands below, and regenerate the experiment table in `recipe.md`. Add one root catalog row per recipe, linking to `recipe.md`.

For another result, copy the three files from `templates/recipe/NNN-YYYY-MM-DD-description/` into a new numbered result folder. The existing result remains a snapshot of its configuration.

A baseline experiment holds the output of the baseline runner instead of a hand-written statistics report. Name it `NNN-YYYY-MM-DD-baseline`, adding a suffix when its configuration differs from the recipe default, and add it with `run_baseline.py import` — the [import recipe](baseline.md#import-a-baseline-run) creates the folder, the marked summary, `results.json`, and the complete `profile.yaml`; you add only optional notes. The generator writes the title from the folder name (or the profile `title` key) and renders `results.json` into the marked results block, and preserves authored text outside the markers. `--check` fails when `results.json` or the title has changed but has not been regenerated. See the [baseline contract](baseline.md) for the result format.

A session experiment reports a real coding session against a launched instance instead of a hand-counted console log. Add it with `run_baseline.py session <instance> --create <slug>` — the [session recipe](baseline.md#report-a-coding-session) creates the folder, aggregates the engine logs, and seeds `profile.yaml`. The generator renders `session-results.json` into the session markers; keep narrative outside them. Use the [generation commands](#generate-configuration-guides) after editing the JSON. Strata logs carry no timestamps, so window filtering and the wall-clock span apply to timestamped logs; the report shows everything else as `unavailable`.

Both commands seed their marked report from `templates/recipe/baseline-summary.md` or `templates/recipe/session-summary.md`; `results.json` and `session-results.json` hold the machine-readable run data behind it. Each experiment uses one result type; folders containing both are rejected. Generated reports require exactly one matching, ordered marker pair.

Follow the [recipe page template](../templates/recipe/recipe.md). Title a text recipe `Model / Format Publisher Quantization` and a browser service with its service name. Open with the model or service, runtime and relevant defaults. Place the setup link directly below the introduction when available, then any use cases and the experiment markers. Write `setup.md` for an empty model data directory. Put shared preparation behavior in the runtime guide and machine-specific results in dated experiments. Omit local installation status, pending runs and decision history from recipe guides. Report what the runtime actually allocated in the dated experiment’s `summary.md`, citing the engine log or measurement rather than inferring it from a configured value. The generator builds its experiment table from report titles, ordered by folder number descending, and links to each configuration and summary. End with the catalog link and, for container recipes, the shared runtime guide.

For example, three experiments in one recipe can be:

```text
001-2026-11-14-baseline/
002-2026-11-15-baseline-draft-off/
003-2026-11-16-coding-medium/
```

Folders sort by sequence in GitHub and file browsers; the recipe index shows the highest number first. The suffix identifies the workload or configuration variant. Keep changing status such as “current” out of folder names.

## Experiment profile

Use the target checkpoint’s display name in `model.name`. For GGUF, take the published weight filename and remove the directory, shard suffix and extension, as in `Qwen3.8-Flash-Next-UD-IQ3_XXS`. For generic safetensors shards, use the published repository name and the target’s recorded quantization, as in `Qwen3.8-27B-exl3-SC_3.00bpw_H4`. Record the engine and server in the software fields.

`profile.yaml` supplies the configuration guide, the Run configuration block in `summary.md`, and the GPU, memory and runtime labels in the recipe index. Edit the profile and keep the generated markers. Generation uses the recorded fields in a fixed order, with no lookup of active runtime pins. Leave unknown values empty. For a manual session, fill the same software, model and effective serving fields from the running setup.

| Section | Content |
|---|---|
| `id` | Model / format identity; shared by experiments regardless of their hardware. |
| `recipe_folder` | Exact recipe directory name, without `recipes/`. Set it for new service-first recipes. |
| `hardware`, `os` | Measured host facts (CPU, RAM, GPU, driver). |
| `software` | Harness, engine release and source revision, server, ROCm release, base image digest, and actual running image ID. |
| `model` | Identity and quantization from the recipe locks. |
| `settings.serving` | Context, cache, drafting, vision — what the server was set to. |
| `settings.sampling` | `mode` preset name and/or explicit sampler parameters. |
| `settings.thinking` | Whether and how thinking was enabled. |
| `settings.requests` | Endpoint, streaming, output caps, concurrency. |
| `settings.notes` | The only free-text field; rendered last as "Experiment notes". |

Keys inside the `sampling`, `thinking`, and `requests` groups come from fixed whitelists — an unknown key is a generation error, so extend the generator's registry in a code change when the domain grows. Values already recorded by `results.json` (baseline sampling policy) must not be duplicated in the profile; the generator renders them from the run. A baseline experiment's whole profile comes from `run_baseline.py import`; a session experiment's from `run_baseline.py session` — hand-editing is then a deliberate correction, not the normal path.

## Container recipes

For automatic Pi registration, supply one provider with one target model in `config/pi.models.json`. Give each independently served recipe its own provider key. Use the served API ID as `id` and omit `name`. Pi displays the ID. Experiment profiles identify the published checkpoint. The launcher uses the recipe file as defaults and updates the user entry at launch.

Copy `templates/container/` into the recipe alongside the base template. Select an existing shared runtime in `config/launch.json` and provide model locks, native server settings, and Pi metadata.

For a browser-only recipe like [ComfyUI](../recipes/comfyui/recipe.md), use a [launch manifest](../recipes/comfyui/config/launch.json) with only `runtime` and `port`. Keep checkpoint pins and the acceptance workflow with the recipe or runtime. Pi metadata and an LLM baseline do not apply.

For workflows that share the ComfyUI service, add one task-oriented guide under `recipes/comfyui/use-cases/<task>.md` and link it from the recipe’s **Use cases** section. Write the steps for the browser UI and reuse the recipe’s model-folder instructions. Identify the template, required files, settings, and expected output. Keep the browser steps together. If a preparation command is available, place it under **Optional model preparation** immediately after those steps. For one-command preparation, list the workflow’s pinned artifacts in `recipes/comfyui/config/workflows/<workflow>.lock.json` and link the command from the guide. Use the Hugging Face path relative to the repository in `filename`: the host mirrors its model subfolder, or uses `checkpoints/` for a bare filename.

```text
recipes/<recipe-id>/
  recipe.md
  setup.md
  config/
    launch.json
    models.lock.json
    <native-server-config>
    pi.models.json
  NNN-YYYY-MM-DD-description/
    profile.yaml
    configuration.md
    summary.md
    results.json         # Optional: baseline run data
    session-results.json # Optional: coding-session activity

runtimes/<runtime>/
  runtime.json
  container/
  scripts/

docs/runtimes/<runtime>.md
```

A runtime owns the image reference, API-server/engine pairing, build locks, and reusable scripts. A recipe selects the runtime and supplies model artifacts, preparation settings, native serving configuration, and client metadata. Keep weights and conversion working files outside Git. Each recipe's model data lives under `<data home>/recipes/<recipe-id>/`, derived from the recipe folder name. Strata stores GGUF shards under `models/` and uses the shared projector in the data root. ExLlamaV3 keeps the downloaded target and original draft in their model-lock directories. Container runtimes support `<runtime>/releases/<build-key>` selectors, with a release descriptor and build lock alongside the shared runtime scripts. Build-specific outputs live under `prepared/<build-key>/` inside each recipe’s data folder. Native serving paths must agree with the prepared paths.

Use the [container setup template](../templates/container/setup.md) for the title, section order and shared wording. Put disk requirements with model preparation. Text services include a baseline and Pi selection. Browser services include their generation check. Runtime guides own build instructions, preparation/retry behavior, engine-specific capabilities, and file logs. Give one standalone start command and the endpoint in each Launch section. Link to the launcher guide for installation, diagnostics, overrides, logs, stopping, and the TUI. The Pi guide covers client installation and model registration. Use literal recipe IDs and paths in standalone commands throughout the documentation, including inline examples. In multi-command blocks, define any shorthand variables in the same block. For run-specific arguments, tell readers where to obtain the value or the exact command. Shared scripts take `--recipe` explicitly. Each API check accepts a model identifier; avoid model-specific defaults in shared code.

For a new runtime, use `templates/runtime/` for its descriptor and `templates/runtime-guide.md` for its guide. Pin the base image digest, source revisions, and non-APT build dependencies. Keep engine-specific preparation and native settings in that runtime's integration. Follow [launcher conventions](launcher.md#shared-runtimes).

Dockerfiles that install APT packages use the official live repositories for the base distribution release, including its updates and security suites. Keep signature and index freshness checks enabled. Declare `ARG APT_REFRESH` before the APT layer so the launcher supplies a fresh value on every build attempt. In that layer, refresh the indexes, install only the needed packages, clean the indexes, and record the installed OS package versions. Do not use dated snapshots or upgrade the entire base image. Images without APT installs do not declare this argument.

Link `setup.md` from `recipe.md` and from configuration and summary footers. Record exact engine/server revisions and image identity in each measured profile. The launcher records the runtime descriptor, build lock, and actual Docker image ID at startup. Import the run from a checkout that matches its recorded configuration hashes. For a published candidate, retain the build input commit in the repository so its Dockerfile and patches remain accessible.

## Shared guides

Use the [launcher guide](launcher.md) for container commands, instance naming, and launch-manifest fields. Follow [Pi setup](clients/pi.md) for client installation and the recipe's setup page for its provider configuration.

Install the pinned development dependencies using [development setup](project-instructions.md#development-dependencies-and-checks) before running the generator. Run the repository checks described there after changing code or templates.

## Generate configuration guides

Shared experiment templates live in `templates/recipe/`. The [generator](../scripts/generate_configurations.py) turns their completed profiles into configuration guides and updates recipe experiment tables.

Generate the guides, then check that they are current:

```bash
.venv/bin/python scripts/generate_configurations.py
.venv/bin/python scripts/generate_configurations.py --check
```

Edit the result profiles to change configuration details. The generator renders each result's `profile.yaml` into the marked section of the `configuration.md` in the same folder. Each result has its own guide and report. Text outside the markers stays editable. YAML key order controls table order. Store explanatory notes as YAML values; YAML comments are not rendered.

Run generation after editing a profile, `results.json`, or `session-results.json`, or adding an experiment. Commit the source data and generated Markdown together. `--check` exits unsuccessfully when the generated section needs updating and leaves files untouched.

On Windows, use `.venv\Scripts\python.exe` in place of `.venv/bin/python`.

## Revision links

Use full commit URLs for source revisions in profiles, for example:

```yaml
software:
  revision: https://github.com/Niko1221/Strata/commit/dbb2d168cffa8cf793d9325358809d5263c7c6b0
model:
  revision: https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/commit/ed59f92082b1e93c0e96d60a8b11aab089b52f09
```

Add the corresponding display labels, such as `software.revision: Strata revision` and `model.revision: Model revision`. The generator renders HTTP(S) values as clickable links and displays commit URLs using the first eight characters of the hash. The link retains the complete revision. Release version strings remain plain text. Build and model lock files retain the raw revisions consumed by preparation scripts.

### Releases and container image tags

When an upstream release tag points to the recorded commit, store its release URL in the version field and keep the commit URL separately. For annotated tags, compare the peeled commit (`refs/tags/<tag>^{}`). Verify the release page exists. For example, ExLlamaV3's recorded commit matches `v1.6.6`:

```yaml
software:
  engine_version: https://github.com/turboderp-org/exllamav3/releases/tag/v1.6.6
  engine_version_note: https://github.com/turboderp-org/exllamav3/commit/bd1f519172406a9560bd5c90e61000691bb69a07
```

The generator displays the release tag as link text. A version reported by the application remains a version string until an exact release match is verified. Record links during profile preparation; generation works offline.

For container profiles, record the tag used at preparation alongside the pinned image reference:

```yaml
software:
  base_image_tag: https://hub.docker.com/r/rocm/dev-ubuntu-24.04/tags?name=10.1.0-full
  base_image: rocm/dev-ubuntu-24.04@sha256:5ed1362ea542a928651e4c710b44024ebe98870f74159cb70f0265aec8ef0abe
labels:
  software.base_image_tag: Base image tag at preparation
```

The optional `labels` mapping overrides the built-in label for one path; see [Display labels](#display-labels).

Docker Hub tag links display as `repository:tag`. Tags can move; the full digest identifies the image used. Tag pages provide image metadata, while the profile and build lock retain the recorded digest. These fields apply to container recipes.

## Display labels

The generator owns a built-in label registry for every canonical profile path, so a profile needs no `labels` mapping for standard fields. The section headings are `Serving`, `Sampling`, `Thinking`, `Requests`, and `Experiment notes`. Add an optional `labels` mapping only to override one path for that experiment, for example `labels: {requests.max_output_tokens: Response length limit}`; keys are dotted paths within `settings`. Unknown dotted paths render from their key and are reported when generating, so extend the generator's registry in a code change when a new standard field appears. Keep units in labels where useful. The labels mapping itself is omitted from the generated guide.

The profile identifier supplies the configuration guide’s title. Use this footer order:

| Document | Links |
|---|---|
| Configuration | Recipe · Results · Build and run (container recipes) · Profile YAML · Results data (baseline only) |
| Summary | Recipe · Configuration · Build and run (container recipes) · Profile YAML · Results data (baseline only) |

The generator writes the configuration footer. Baseline imports and session creation add **Build and run** when the recipe has `setup.md`. Use the same link order in hand-written summaries. Record speculative decoding under `settings.serving`.

## Recipe identity and folder name

Use `Model / Format` for `id`. Qualify independently maintained quantizations in the format, such as `GGUF Unsloth UD-IQ4_XS`. To form `recipe_folder`, lowercase both parts, replace runs of characters other than ASCII letters, digits, periods and hyphens with a hyphen, trim outer hyphens from each part, then join the parts with a hyphen and prefix the service (`tabbyapi-` or `strata-`). For Strata variants, the folder may omit `gguf-` between the model and the variant; the profile `id` still includes `GGUF`.

| `id` | `recipe_folder` |
|---|---|
| `Example-27B / EXL3` | `tabbyapi-example-27b-exl3` |
| `Example-27B / GGUF Unsloth UD-IQ4_XS` | `strata-example-27b-unsloth-ud-iq4-xs` |

Baseline imports and session reports reuse the existing profile caption. Without an existing profile, they need a recognizable format token in the recipe folder, such as `exl3` or `gguf`. To import the first result directly for a new Strata recipe, include `gguf` in the folder name (for example, `strata-example-27b-gguf-unsloth-ud-iq4-xs`). For a folder without a recognizable format token, author an experiment with an explicit `id` and `recipe_folder` before importing reports.

Keep the same folder and numbering when the GPU or its capacity changes. Record the observed GPU and memory in each experiment's `hardware` section; leave unknowns null. The folder is also the launcher ID and model-data path. Historical four-part profiles remain readable, but do not supply measured hardware. See [recipe identifiers](launcher.md#recipe-identifiers) for supported historical operands.

Report measured capacities in GiB or MiB, matching the profile's `_gib` fields and the units in `results.json`. Use GB for a vendor's advertised capacity. Derive disk requirements in GiB from `config/models.lock.json` or the prepare script's output.

The generated guide omits null values, blank strings, empty lists/mappings, and sections containing only empty values. Numeric zero and boolean false remain visible.


---

[All recipes](../README.md) · [Launcher](launcher.md) · [Development](project-instructions.md)
