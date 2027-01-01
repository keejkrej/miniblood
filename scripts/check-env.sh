#!/bin/sh
# Keep the caller's profiles, provider keys, proxy settings and MCODE_BIN out
# of the check process. Individual CLI fixtures create their own environments.
set -eu
# Test profiles must stay private even if the caller uses a shared umask.
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 1' HUP INT TERM
env -i PATH="$PATH" LANG=C.UTF-8 HOME="$scratch" TMPDIR="$scratch" \
    BLOOD_OFFLINE=1 BLOOD_TOOLCHAIN_AUTO=0 "$@"
