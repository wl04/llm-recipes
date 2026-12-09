#!/usr/bin/env bash
set -euo pipefail
usage() {
    echo "Usage: bash $0 recipe-directory {download|quantize-draft|upgrade-local} [model-directory] [options]" >&2
    echo "download accepts --no-draft; upgrade-local accepts donor, copy, verification and draft options." >&2
    exit 2
}
if [[ $# -lt 2 || ( "$2" != download && "$2" != quantize-draft && "$2" != upgrade-local ) ]]; then
    usage
fi
runtime_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
scripts_dir=$(cd -- "$runtime_dir/../../scripts" && pwd)
python=${LLM_RECIPES_PYTHON:-}
if [[ -z "$python" ]]; then
    if [[ -x "$scripts_dir/../.venv/bin/python" ]]; then
        python="$scripts_dir/../.venv/bin/python"
    else
        python=python3
    fi
fi
recipe_dir=$(cd -- "$1" && pwd)
action=$2
shift 2
if [[ $# -gt 0 && "$1" != --* ]]; then
    model_dir=$1
    shift
else
    model_dir=$("$python" "$scripts_dir/paths.py")
fi
if [[ $action == download ]]; then
    if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --no-draft ) ]]; then
        usage
    fi
elif [[ $action == quantize-draft && $# -gt 0 ]]; then
    usage
fi
exec "$python" "$runtime_dir/scripts/prepare_models.py" \
    --host --recipe "$recipe_dir" --models "$model_dir" "$action" "$@"
