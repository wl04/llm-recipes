#!/usr/bin/env bash
# CPU-only checks: ruff (lint + format), typos, mypy, pytest, and ShellCheck.
# Same command locally and in CI: bash scripts/check.sh
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

# Default discovery follows pyproject.toml; an explicit path includes the legacy suite.
pytest_args=()
if (( $# == 1 )) && [[ $1 == --legacy-tests ]]; then
    pytest_args=(tests)
elif (( $# != 0 )); then
    echo "Usage: bash scripts/check.sh [--legacy-tests]" >&2
    exit 2
fi

if [[ ${CI:-} == true ]] && ! command -v shellcheck >/dev/null; then
    echo "shellcheck is required in CI" >&2
    exit 1
fi

# Prefer the repository virtualenv; fall back to tools on PATH (CI).
tool() {
    local name=$1
    shift
    if [[ -x ".venv/bin/$name" ]]; then
        ".venv/bin/$name" "$@"
    else
        "$name" "$@"
    fi
}

tool ruff check .
tool ruff format --check .
tool typos
tool mypy
# The Strata runtime is checked on its own: both runtimes carry same-named helpers.
tool mypy runtimes/strata
tool mypy runtimes/comfyui
tool pytest "${pytest_args[@]}"
tool python scripts/generate_configurations.py --check
tool python scripts/generate_tui_screenshots.py --check

if command -v shellcheck >/dev/null; then
    find scripts runtimes -name '*.sh' -not -path '*/.venv/*' -exec shellcheck {} +
else
    echo "shellcheck not installed; skipping shell checks" >&2
fi
