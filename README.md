```text
██╗     ██╗     ███╗   ███╗    ██████╗ ███████╗ ██████╗██╗██████╗ ███████╗███████╗
██║     ██║     ████╗ ████║    ██╔══██╗██╔════╝██╔════╝██║██╔══██╗██╔════╝██╔════╝
██║     ██║     ██╔████╔██║    ██████╔╝█████╗  ██║     ██║██████╔╝█████╗  ███████╗
██║     ██║     ██║╚██╔╝██║    ██╔══██╗██╔══╝  ██║     ██║██╔═══╝ ██╔══╝  ╚════██║
███████╗███████╗██║ ╚═╝ ██║    ██║  ██║███████╗╚██████╗██║██║     ███████╗███████║
╚══════╝╚══════╝╚═╝     ╚═╝    ╚═╝  ╚═╝╚══════╝ ╚═════╝╚═╝╚═╝     ╚══════╝╚══════╝
```

[![Launcher CPU gate](https://github.com/wl04/llm-recipes/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/wl04/llm-recipes/actions/workflows/check.yml)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

# llm-recipes

Prepare and run compatible local language models on Linux. Save a **Profile** that selects a model variant, runtime release, device and settings. Review **Prepare** to see what needs downloading, building or converting. **Start** is a separate decision. No predefined recipe or Git checkout is needed to use the installed launcher.

[Installation and workstation checks](docs/operator-guide.md) · [CLI examples and recovery](docs/commands.md) · [Actions](docs/ui/actions.md) · [Navigation](docs/ui/navigation.md)

## Install

With [uv](https://docs.astral.sh/uv/) and Git installed, run this from any directory:

```bash
uv tool install --python 3.14 git+https://github.com/wl04/llm-recipes.git
```

uv installs `llm-recipes` from the development branch `main` in an isolated environment it manages. You don't need to clone the repository or activate a virtual environment. If uv reports that its tools directory is not on `PATH`, run `uv tool update-shell` and reopen your terminal.

To pin a published version, see [Choose a launcher version](docs/releases.md#choose-a-launcher-version). Check `llm-recipes --version` before first use. If an older `llm-recipes` command is already installed, resolve the conflict rather than using `--force`. For a verified offline installation with rollback, follow the [operator guide](docs/operator-guide.md#install-from-audited-sources) instead.

![Profiles dashboard with synthetic data](docs/ui/screens/dashboard.svg)

## First run

The launcher includes verified starter build inputs for Strata, TabbyAPI with ExLlamaV3, and Radiance on Linux x86-64 with AMD `gfx1201`. The package does not include Docker images or model weights. See [runtime and tool evidence](docs/research/dependencies.md#strata) for exact pins and test limits.

1. Run `llm-recipes tui`. On first launch, check the [storage location](docs/ui/screens/storage.svg) and available space. Accept the proposed directory or enter a new, empty absolute path. Select **Initialize** (`Ctrl+S`) to save it and open **Profiles**. `Esc` cancels without creating a store.
2. Open **Runtimes**. Select a runtime, open **Versions** (`v`), choose the exact release (`v`), then select **Build only** (`b`). Review the bundle, pinned base, transfers and build mode. Approve the build and follow it in **Jobs**. No model, profile or manual import is needed.
3. Open **Models → Import model** (`Alt+I`). Enter a folder or complete file set, choose a transfer method, and check its effects before selecting **Approve import**. Then create a profile (`n` in **Profiles**), choose the variant, registered release and device, and save with `Ctrl+S`. Review preparation with `p` and launch with `g`. See [local model import](docs/commands.md#local-import-and-acquisition).
4. In **Instances**, inspect logs, connect, verify inference or stop the service. You can [connect Pi to the running model](docs/clients/pi.md#connect-pi-to-a-local-model) with a separate approval. Monitor needs no benchmark tool. BetterBench is a separate, optional installation.

For noninteractive setup, run `llm-recipes init` for the configured location or `llm-recipes init --data /mnt/ai/llm-recipes` to save a custom directory. Check `llm-recipes paths` before and after setup. Initialization does not move an existing store. See [storage and recovery](docs/operator-guide.md#choose-storage-before-initialization).

For a CLI build, use `llm-recipes runtimes list` to find an exact release ID and `llm-recipes runtimes build RELEASE --dry-run` to preview it. See [runtime commands](docs/commands.md#runtime-registration-and-provisioning) for exact approval and manual bundle import.

## Development

For development and tests only, use CPython 3.14 and uv 0.11.20. Make Python 3.12 available for the isolated container helper checks. From the project root:

```bash
export UV_PROJECT_ENVIRONMENT=.venv-launcher
uv sync --locked
.venv-launcher/bin/llm-recipes --help
```

Start with [focused local checks](docs/project-instructions.md#checks) for the files and behavior you change. CI runs the full CPU matrix on every pull request.

The CPU gate builds and installs a wheel outside the checkout. Set `LLM_RECIPES_WHEELHOUSE` to a directory of locked runtime wheels for offline kit assembly. Otherwise the builder fetches those specific wheels. Docker, hardware, client writes and workload execution are simulated in the tests.

Start with the [architecture](docs/architecture/launcher.md), [runtime contracts](docs/architecture/runtimes.md) and [terminal interaction](docs/architecture/terminal.md). See [GitHub Issues](https://github.com/wl04/llm-recipes/issues) for open work. The [legacy-final tag](https://github.com/wl04/llm-recipes/tree/legacy-final) preserves the pre-redesign source for reference only.

Use the [launcher redesign agent cheatsheet](docs/ui/agent-cheatsheet.md) to start a task, request a review or hand off work to a fresh session. To inspect proposed screens without running the launcher, build the [offline design preview](docs/ui/design/README.md).

### Reset a development installation

**Destructive: use only for disposable launcher data.** Back up anything you need, including models imported with **Move**. Close the launcher and finish or reconcile its Jobs. Stop any launcher-managed instances before erasing the store. Do not move or mount any of the listed directories while the script runs.

From the upstream `main` checkout on Linux, run as your normal user. Use Python 3.11 or later for `python3` and unset `LLM_RECIPES_DATA` if it is set.

```bash
git pull --ff-only origin main && bash scripts/reset-launcher.sh
```

[The reset script](scripts/reset-launcher.sh) lists the directories and requires `DELETE` before making changes. It uninstalls the `uv tool` launcher, removes its XDG config, state, data, cache and account authority, and installs the checked-out `origin/main` commit with Python 3.14.

To remove launcher files **without reinstalling**, run `bash scripts/reset-launcher.sh --purge-only`. Pass the absolute paths of any dedicated custom launcher data directories as positional arguments, even if their store registration is missing. Use the same XDG settings as the installation. You can rerun either command after an interrupted purge. Neither command touches Docker images, containers, or build cache, or supports managed release kits.

## License

`llm-recipes` is licensed under the [MIT License](LICENSE). Third-party runtimes, model weights and tools have their own licenses.
