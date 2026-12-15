# llm-recipes project instructions

Follow the general rules in `~/Dev/AGENTS.md` and the [backend](plans/launcher-backend.md), [TUI](plans/launcher-tui.md) and [library](plans/launcher-libraries.md) contracts. See [delivery evidence](plans/launcher-implementation-progress.md). Use only our own code, our repository's applicable reference code and public APIs of approved dependencies. Preserve provenance. Never import, execute, package or scan `legacy/` in active checks. Consult specific archived files for extraction only; never run the archived tests.

## Boundaries

- Python 3.14 host under `src/llm_recipes/`. Keep the Strata helper closure compatible with Python 3.12. Keep container dependencies separate. The installed wheel must not assume Git, a checkout or a particular working directory.
- Domain policies are pure. Application services take explicit ports. Infrastructure implements them. Only bootstrap selects providers. CLI and Textual use the same immutable values and services. Use narrow typed interfaces, no UI decisions in the backend, no orchestration in adapters.
- Observation, review, admission and execution are separate. Commands recheck scope and identity; never broaden approval. Distinguish missing, inaccessible, changed and uncertain. Preserve ownership and claims until reconciled. Redact secrets before any output or persistence. Bind services only to loopback. Follow R1–R6 in the backend plan.
- Test first: reproduce refusal, success and recovery with CPU fixtures. Use `test_operation_behavior_context`, isolated temporary roots, bounded waits, fake external boundaries and real services. No real credentials, workstation changes, model transfers, Docker/GPU operations, client configuration or benchmarks. Never use an existing installation or data root for tests.

## Checks

Make Python 3.12 available to `uv python find --no-project --offline 3.12` for the isolated Strata helper checks. The host environment uses Python 3.14. Do not install container dependencies in either check interpreter.
Use `export UV_PROJECT_ENVIRONMENT=.venv-launcher` and `uv sync --locked` with uv 0.11.20. Run focused checks with `.venv-launcher/bin/python -m pytest tests/<path>`, Ruff and strict mypy. Use `uv lock` and `uv export --locked --no-dev --no-emit-project --no-header -o requirements-runtime.txt` to generate locks. Do not edit generated outputs. Run `bash scripts/check.sh` serially at integration. It is the mandatory CPU gate locally and in `.github/workflows/check.yml`. Use ShellCheck for hand-formatted shell scripts. Pyright provides editor feedback. Keep exclusions narrow. Check active docs, packaged resources and isolated execution. Add new generators and helper checks to the gate as they land.

## Ownership

The integration lead owns shared contracts, schema numbering, entry points, dependencies, bootstrap, CI, common fixtures, generated output and integration docs. One writer per worktree. Workers edit only assigned paths, run focused checks, report actual results and limitations, and never delegate or push. Resolve contract changes with the lead. Use Context7 before using new library APIs. Keep expensive checks serial. Require fresh independent review at each gate.
