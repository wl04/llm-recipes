#!/bin/sh
set -eu

status=0
output=$(busybox timeout -s KILL 45 rad-kbench \
    --fixture /opt/radiance/share/radiance/kernels.rkb \
    --kernels libr4d:libref --op rmsnorm --no-cache --verbose) || status=$?
printf '%s\n' "$output"
if [ "$status" -ne 0 ]; then
    printf 'Radiance kernel replay failed (exit %s).\n' "$status" >&2
    exit "$status"
fi

# v2.9.0 prints the domain and row name, not the library, on each verbose replay row.
# Of the selected libraries, only libr4d provides the device row rmsnorm_bf16.
row='^[[:blank:]]+rmsnorm[[:blank:]]+.*[[:blank:]]+device[[:blank:]]+rmsnorm_bf16'
metrics='[[:blank:]]+rel=[^[:space:]]+ max_abs=[^[:space:]]+ max_rel=[^[:space:]]+ tol=[^[:space:]]+'
if ! printf '%s\n' "$output" | busybox grep -Eq "${row}${metrics} ok( \(exact\))?$"; then
    printf 'Radiance kernel replay reported no passed libr4d rmsnorm device case.\n' >&2
    exit 1
fi
