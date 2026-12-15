#!/bin/sh
set -eu

: "${LLM_RECIPES_RADIANCE_CONFIG:?Set LLM_RECIPES_RADIANCE_CONFIG to the complete Radiance YAML}"
umask 077
config_file=$(busybox mktemp /tmp/radiance-config.XXXXXX)
printf '%s' "$LLM_RECIPES_RADIANCE_CONFIG" > "$config_file"
unset LLM_RECIPES_RADIANCE_CONFIG
exec radiance --config "$config_file"
