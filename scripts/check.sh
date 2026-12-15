#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if (( $# )); then
    echo 'Usage: bash scripts/check.sh' >&2
    exit 2
fi
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-launcher"
uv sync --locked --python 3.14
export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
work=$(mktemp -d "${TMPDIR:-/var/tmp}/launcher-gate.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
uv export --locked --no-dev --no-emit-project --no-header > "$work/runtime.txt"
cmp requirements-runtime.txt "$work/runtime.txt"
ruff check --no-cache src tests scripts runtimes/strata runtimes/tabbyapi
ruff format --no-cache --check src tests scripts runtimes/strata runtimes/tabbyapi
typos src tests scripts docs README.md pyproject.toml .github/workflows
mypy
shellcheck scripts/*.sh runtimes/{strata,tabbyapi}/{start,convert} runtimes/radiance/start
helper_python=$(uv python find --no-project --offline 3.12)
"$helper_python" -I -S -B scripts/check_strata.py "$work"
python scripts/generate_ui_graph.py --check
python -m scripts.generate_screenshots --check
python -m pytest -q --durations=25
python scripts/check_distribution.py
