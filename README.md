# llm-recipes

Prepare and run compatible local language models on Linux. Save a **Profile** that selects a model variant, runtime release, device and settings. Review **Prepare** to see what needs downloading, building or converting. **Start** is a separate decision. No predefined recipe or Git checkout is needed to use the installed launcher.

[Installation and workstation checks](docs/operator-guide.md) · [CLI examples and recovery](docs/commands.md) · [Actions](docs/ui/actions.md) · [Navigation](docs/ui/navigation.md)

![Profiles dashboard with synthetic data](docs/ui/screens/dashboard.svg)

## First run

Use CPython 3.14 and uv 0.11.20. The [operator guide](docs/operator-guide.md) covers trusted local installation, private storage and upgrades. This is a development build, not a published kit. The supported runtime bundles target Linux x86-64 and AMD `gfx1201`: Strata, TabbyAPI with ExLlamaV3, and a pinned Radiance release. See [runtime and tool evidence](docs/plans/launcher-dependency-evidence.md) for exact pins and test limits.

1. Run `llm-recipes paths` and check the locations. Run `llm-recipes init` only for a new, empty store. Never point it at another installation's data.
2. Run `llm-recipes tui`. In **Profiles**, press `n`. Use `Ctrl+L` to register a local model and `Ctrl+T` to install a trusted bundle. You can also manage them in **Models** and **Runtimes**.
3. Choose the variant, release and device. Save with `Ctrl+S`. Review preparation with `p` and follow the work in **Jobs**. Check the exact launch with `g`.
4. In **Instances**, inspect logs, connect, verify inference or stop the service. Monitor needs no benchmark tool. BetterBench is a separate, optional installation.

## Development

Make Python 3.12 available for the isolated container helper checks. From the project root:

```bash
export UV_PROJECT_ENVIRONMENT=.venv-launcher
uv sync --locked
.venv-launcher/bin/llm-recipes --help
bash scripts/check.sh
```

The CPU gate builds and installs a wheel outside the checkout. Set `LLM_RECIPES_WHEELHOUSE` to a directory of locked runtime wheels for offline kit assembly. Otherwise the builder fetches those specific wheels. Docker, hardware, client writes and workload execution are simulated in the tests.

See [project instructions](docs/project-instructions.md) and [implementation status](docs/plans/launcher-implementation-progress.md). The unsupported reference in `legacy/` is not installed or tested.
