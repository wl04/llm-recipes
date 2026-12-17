#!/usr/bin/env bash
set -euo pipefail

die() { printf '%s\n' "$*" >&2; exit 1; }

uid=$(id -u)
(( uid != 0 )) || die 'Run as your normal user, not with sudo.'
(( $# <= 1 )) || die 'Usage: reset-launcher.sh [registered-custom-data-dir]'
[[ ! -v LLM_RECIPES_DATA ]] || die 'Unset LLM_RECIPES_DATA before running this script.'
[[ $(git branch --show-current) == main ]] || die 'Run from the llm-recipes main checkout.'
repo=$(git rev-parse --show-toplevel)
commit=$(git rev-parse HEAD)
origin=$(git config --get remote.origin.url) || die 'The checkout has no origin remote.'
case "${origin%.git}" in
    https://github.com/wl04/llm-recipes|git@github.com:wl04/llm-recipes|ssh://git@github.com/wl04/llm-recipes) ;;
    *) die 'Use a checkout with wl04/llm-recipes as origin.' ;;
esac
[[ "$commit" == "$(git rev-parse refs/remotes/origin/main)" ]] ||
    die 'The checkout must match origin/main. Run git pull --ff-only first.'
account_home=$(getent passwd "$uid" | cut -d: -f6)
[[ -n "$account_home" && "$HOME" == "$account_home" ]] || die 'HOME must match your account home.'

exec python3 -I "$(dirname -- "${BASH_SOURCE[0]}")/reset_launcher.py" "$repo" "$commit" "${1:-}"
