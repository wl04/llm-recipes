#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

usage() {
    echo 'Usage: bash scripts/check.sh [all|fast|integration|tui|tui-services|tui-resources|tui-controls|layout|distribution]' >&2
    exit 2
}

(( $# <= 1 )) || usage
lane=${1-all}
case "$lane" in
    all|fast|integration|tui|tui-services|tui-resources|tui-controls|layout|distribution) ;;
    *) usage ;;
esac
if [[ -n ${PYTHONOPTIMIZE:-} && $PYTHONOPTIMIZE != 0 ]]; then
    echo 'The CPU gate requires assertions.' >&2
    exit 2
fi
unset PYTEST_ADDOPTS
SECONDS=0
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-launcher"
uv sync --locked --python 3.14
export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
work=$(mktemp -d "${TMPDIR:-/var/tmp}/launcher-gate.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT

if [[ $lane == all || $lane == fast ]]; then
    uv export --locked --no-dev --no-emit-project --no-header > "$work/runtime.txt"
    cmp requirements-runtime.txt "$work/runtime.txt"
    ruff check --no-cache src tests scripts
    ruff format --no-cache --check src tests scripts
    typos src tests scripts docs README.md pyproject.toml .github/workflows
    mypy
    runtime_contexts=src/llm_recipes/runtime_contexts
    shellcheck scripts/*.sh "$runtime_contexts"/{strata,tabbyapi}/{start,convert} "$runtime_contexts"/radiance/start
    python scripts/generate_ui_graph.py --check
fi
if [[ $lane == all || $lane == integration ]]; then
    helper_python=$(uv python find --no-project --offline 3.12)
    "$helper_python" -I -S -B scripts/check_strata.py "$work"
fi
if [[ $lane == all || $lane == layout ]]; then
    python -m scripts.generate_screenshots --check
fi

status=0
python -m pytest -q -ra -p tests.lanes --lane "$lane" --durations=25 \
    --junitxml="$work/report.xml" || status=$?
if [[ -f $work/report.xml ]]; then
    python scripts/gate_summary.py "$lane" "$work/report.xml" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
elif (( status == 0 )); then
    echo 'Missing pytest report' >&2
    exit 1
fi
if (( status )); then
    exit "$status"
fi
if [[ $lane == all || $lane == distribution ]]; then
    python scripts/check_distribution.py
fi
printf '\n%s gate: %ds including setup and non-pytest checks.\n' "$lane" "$SECONDS" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
