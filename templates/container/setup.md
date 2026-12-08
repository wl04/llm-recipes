# Model setup

<!-- Substitute the actual recipe ID and paths in every standalone command. A multi-command block may use a shell variable if it sets the variable before use in that block. Shared behavior belongs in runtime, launcher, and client guides. Remove authoring instructions after filling in this template. -->

## Runtime and capacity

Link to `docs/runtimes/<runtime>.md#build-and-check`. For a versioned runtime, give the build command that follows the recipe manifest. Give storage needs for an empty model data directory. State hardware requirements from the model or runtime documentation. Link to the runtime guide for automatic file reuse.

## Prepare models

Provide the runtime preparation command with this recipe’s directory and the models root used by the launcher. Link `config/models.lock.json`; describe conversion choices and output location specific to this model. Link the runtime guide for verification, resume, and retry behavior.

## Launch

```bash
llm-recipes start <recipe> --detach
```

Use the recipe’s literal identifier so the command works on its own. Include its API address or browser URL, its readiness endpoint if applicable, and links to its configuration and [launcher commands](../../docs/launcher.md#recipes-and-instances).

## Baseline

```bash
llm-recipes-baseline run <recipe>
```

Include any recipe-specific overrides. Link to [baseline prerequisites and results](../../docs/baseline.md#run-a-baseline).

## Pi

Give the provider and served model ID users select. Link to [Pi setup](../../docs/clients/pi.md#configure-a-recipe) and `config/pi.models.json`.

## Test a runtime upgrade

For a supported runtime, give the recipe-specific upgrade command and link to the [runtime upgrade procedure](../../docs/launcher.md#upgrade-a-container-runtime).

---

[Recipe](recipe.md) · [Runtime](../../docs/runtimes/<runtime>.md)
