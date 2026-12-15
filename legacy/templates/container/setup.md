# Set up <recipe title>

<!-- Use the title from recipe.md. Substitute the actual recipe ID and paths in every standalone command. A multi-command block may use a shell variable if it sets the variable before use in that block. Shared behavior belongs in runtime, launcher, and client guides. Remove authoring instructions after filling in this template. -->

## Build the runtime

Build the pinned image and check GPU access from the repository root.

```bash
python3 scripts/build_runtime.py <runtime> --recipe <recipe> --check
```

## Prepare models

Give disk space for a fresh preparation and describe what the command downloads or converts. For optional weights, identify which check or workflow needs them. Follow the command with links to the model lock and the runtime’s preparation or storage section.

## Launch

```bash
llm-recipes start <recipe> --detach
```

Use the recipe’s literal identifier so the command works on its own. Include its API address or browser URL, its readiness endpoint if applicable, and links to its configuration and [launcher commands](../../docs/launcher.md#recipes-and-instances).

## Baseline

```bash
llm-recipes-baseline run <recipe>
```

For a browser service, use **Check generation** here with its service and generation checks, and omit the Pi section. For a text model, include any recipe-specific overrides. Link to [baseline prerequisites and results](../../docs/baseline.md#run-a-baseline).

## Pi

Give the provider and served model ID users select. Link to [Pi setup](../../docs/clients/pi.md#configure-a-recipe) and `config/pi.models.json`.

## Test a runtime upgrade

For a supported runtime, give the recipe-specific upgrade command and link to the [runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime).

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/<runtime>.md)
