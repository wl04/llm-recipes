# llm-recipes

A Python 3.14 launcher for local language model services on Linux. The five workspaces are Profiles, Models, Runtimes, Instances and Jobs. This branch is under development. See [implementation status](docs/plans/launcher-implementation-progress.md) for validated functionality.

## Development

Use uv 0.11.20. From the project root:

```bash
export UV_PROJECT_ENVIRONMENT=.venv-launcher
uv sync --locked
.venv-launcher/bin/llm-recipes --help
bash scripts/check.sh
```

See [project instructions](docs/project-instructions.md) and [command contracts](docs/commands.md). The unsupported reference in `legacy/` is not installed. Do not point a development build at existing workstation resources.
