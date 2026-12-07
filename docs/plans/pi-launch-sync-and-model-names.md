# Configure Pi on launch and use consistent model names

Implementation and usage are documented in the [Pi guide](../clients/pi.md#configure-a-recipe) and [authoring guide](../authoring.md#experiment-profile).

When Pi is installed, starting a Pi-compatible text recipe from the CLI or TUI should make its model selectable with the launched port, context window, and vision capability. Starting it again with different options should refresh the same entry. Pi displays the served API model ID. Experiment reports identify the published checkpoint, such as `Qwen3.8-Flash-Next-UD-IQ3_XXS`. Engine and API server already have dedicated fields in the experiment profile.

## 1. Fix the names at their source

Use checkpoint-based display names for every text-model recipe, including manually served recipes. For launcher-managed text models, keep the recipe's `config/pi.models.json` as the source of its Pi provider key, API model ID and adapter compatibility. For GGUF recipes, use the published target weight filename as the display name. Drop the directory, the final `.gguf` extension and any trailing shard suffix such as `-00001-of-00004`. Keep the publisher’s spelling, including version dots, hyphens, underscores and variant markers. Read the target weight from the recipe lock or, for a manually served recipe, the experiment’s recorded target artifact. The vision projector and draft are separate artifacts.

| Recipe | Display name | Where it applies |
|---|---|---|
| [Strata / Unsloth](../../recipes/qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs/config/models.lock.json) | `Qwen3.8-Flash-Next-UD-IQ3_XXS` | Reports |
| [Strata / ISTA](../../recipes/qwen3.8-flash-next-gguf-ista-iq3-xxs/config/models.lock.json) | `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS` | Reports |
| [ExLlamaV3 / TabbyAPI](../../recipes/qwen3.8-27b-exl3/config/models.lock.json) | `Qwen3.8-27B-exl3-SC_3.00bpw_H4` | Reports |
| [LM Studio / GGUF](../../recipes/qwen3.8-27b-gguf/001-2026-11-15-baseline/profile.yaml) | `Qwen3.8-27B-GSQ-RCO-IQ3_XXS-mtp` | Reports. LM Studio starts the model outside the launcher. |

For generic safetensors shard names, combine the published target repository name with the target quantization when known. For ExLlamaV3, the locked repository is `turboderp/Qwen3.8-27B-exl3` and the [profile for that revision](../../recipes/qwen3.8-27b-exl3/001-2026-11-14-baseline/profile.yaml) records `SC_3.00bpw_H4`. This is a display label assembled from those two fields. Match quantization evidence by target revision when backfilling. Draft conversion arguments describe a different set of weights. Keep provider keys and API model IDs stable so existing Pi selections and API requests keep working.

The baseline and session import paths both call `model_block()`. Select the entry matching the recorded served model ID when available. For older captures without an ID, use the recipe's single unambiguous entry. If the recorded ID has no match, use that ID as the label instead of attributing the run to a different model. Use the locked target filename or a recorded profile matching the served ID and revision. Import reads the checked-in recipe and works on machines without Pi. The generator can then render `model.name` and deduplicate quantization as it already does. [Importer](../../scripts/baseline/importer.py) · [Generator](../../scripts/generate_configurations.py)

## 2. Sync the effective launch to Pi

Make eligibility declarative. Any launchable text recipe that supplies `config/pi.models.json` uses the same sync path, including future engines. A recipe without Pi metadata simply starts. Keep the checkpoint naming rule in effect for all text-model reports regardless of whether Pi is installed.

Check for an executable `pi` on the invoking user’s launcher `PATH` using `shutil.which("pi")` before reading or creating any user Pi files. The CLI and TUI should use the same check, including when Docker requires sudo. If Pi is absent, skip sync silently, even if an old `~/.pi` directory exists. If Pi is installed later, the next successful recipe start creates or updates the entry. This also covers npm and nvm installs when their bin directory is on the launcher's path.

Use the shared confirmed-container-start path in `scripts/launcher.py` for foreground CLI, detached CLI and TUI starts. Resolve the selected recipe first, including locally adopted runtimes. Write as the invoking user once Docker confirms the exact container is running. This happens while a foreground server is running and can precede API readiness. Keep Pi writing separate from recording instance facts so a failure in either operation can be reported accurately. Dry runs, failed Docker starts, baseline runs, upgrade smoke tests and ComfyUI launches should leave Pi untouched. [Launcher](../../scripts/launcher.py) · [TUI](../../scripts/tui.py) · [Baseline lifecycle](../../scripts/baseline/lifecycle.py)

| Pi field | Value on launch |
|---|---|
| Provider `baseUrl` | Host-facing API URL using the resolved port, including `/v1` |
| Model `contextWindow` | Resolved launch context, including CLI or TUI overrides |
| Model `input` | Text for vision off, text and image for CPU or GPU vision |
| Model `id` | Served API model ID, also displayed in Pi |

Merge by provider key and exact model ID into `$PI_CODING_AGENT_DIR/models.json`, defaulting to `~/.pi/agent/models.json`. Create missing directories and entries using the recipe metadata. For existing entries, refresh the fields above and fill missing recipe defaults while preserving custom authentication, thinking settings, unrelated models and providers. Keep Pi's `settings.json` and the recipe file outside this write. Draft mode, KV placement and sampling belong to the server.

Use one Pi selection per recipe, including named launches. The most recent confirmed launch of that recipe supplies its endpoint. The existing recipes have distinct provider keys. Since Pi defines the URL per provider, if changing it would redirect unrelated models the user added to that provider, leave the entry intact and report the conflict.

Serialize launcher updates around the read, merge and atomic replacement. Preserve existing file permissions, create new files with user-only access and skip writing identical content. A malformed or unwritable file should produce an actionable warning with its path while the server keeps running. Honor a custom Pi agent directory after detecting the executable.

## 3. Update existing reports, templates and guides

- Backfill historical `profile.yaml` display names from each experiment’s recorded target weights. Cover all four text-model recipes, including the ExLlamaV3 and LM Studio baselines and coding sessions, the eight Strata profiles carrying the engine suffix, and earlier Strata profiles with a separate quantization field. Use the published name wherever the recorded artifact identifies it. Preserve each experiment's recorded quantization, engine version, settings and raw evidence. A model-name correction needs no benchmark rerun.
- Run `python3 scripts/generate_configurations.py` to regenerate affected configuration pages, summaries and recipe indexes. Preserve authored text outside generated blocks. Keep Pi's user file outside all generators and experiment hashes.
- Update the profile template's `model.name` guidance, the container setup template's Pi section and the authoring guide. Use Unsloth as the sharded GGUF example and ExLlamaV3 as the generic safetensors example. Cover this rule in the manual recipe template as well. Explain it applies to display names and leaves provider keys and served IDs stable.
- In the Pi guide, replace manual merging as the normal setup with launch, wait for the API, then select the provider/model in Pi. Document the executable lookup on the launcher’s PATH, the config path, the last-launch rule and how to see a refreshed entry in an existing Pi session after verifying Pi's reload behavior. Link the guide from the launcher and three text-recipe setup pages. Keep doctor read-only and describe its checks as validation of recipe defaults. [Pi guide](../clients/pi.md) · [Authoring guide](../authoring.md) · [Container setup template](../../templates/container/setup.md)

## Acceptance checks

1. With no `pi` on PATH, verify a successful start creates no agent directory and leaves a pre-existing config byte-for-byte intact. Put a stub `pi` executable on PATH and repeat the launch to verify first-time registration. Exercise both launcher adapters (Strata and TabbyAPI) in a temporary Pi directory. Launch with defaults, repeat the launch, then change the port, context to 262,144 and vision to off. Verify a single entry, the expected URL, context and text-only input, and no write on the identical launch. Launch again with vision enabled and confirm image input returns.
2. Exercise foreground, detached and TUI starts, a newly added text recipe with Pi metadata, a recipe without Pi metadata, two recipes updating concurrently, an existing manually merged entry, and a provider URL conflict. Verify that invalid user JSON survives intact, a Pi warning does not fail a successful server start, and dry runs and unattended checks have no Pi side effects.
3. Import a baseline and a coding session, including a fixture with more than one model entry. Assert the exact Model row for all four recipes, retaining the embedded `-mtp` in the LM Studio target filename and showing each quantization once. Check that the three launcher-managed Pi entries contain the matching API IDs and omit `name` and that each report identifies its actual runtime separately. Run the repository checks and `python3 scripts/generate_configurations.py --check`.
