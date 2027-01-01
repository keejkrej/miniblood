#!/usr/bin/env bash
# Build the isolated worker without modifying the CLI's dependency graph.
set -euo pipefail
umask 077

pin=bd04eeefa43ec70458a5c8a60fe2dea01a18fd16
src=$(cd -- "$(dirname -- "$0")" && pwd -P)
profile=--release
check=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dev) profile=--dev ;;
        --check) check=true ;;
        *) break ;;
    esac
    shift
done
if [[ $# != 1 || $1 != /* || $1 == */ || -d $1 ]]; then
    echo "Usage: $0 [--dev] [--check] /absolute/path/to/mcode-psycho" >&2
    exit 2
fi
out=$1
blood=${BLOOD:-blood}
if [[ $blood == blood ]] && ! command -v blood >/dev/null; then
    blood=$HOME/.blood/bin/blood
fi
if [[ $blood == */* && $blood != /* ]]; then blood=$PWD/$blood; fi

stage=$(mktemp -d "${TMPDIR:-/var/tmp}/mcode-psycho.XXXXXXXX")
pending=
cleanup() {
    rm -rf -- "$stage"
    if [[ -n $pending ]]; then rm -f -- "$pending"; fi
}
trap cleanup EXIT
stage=$(cd "$stage" && pwd -P)
export TMPDIR="$stage" BLOOD_TOOLCHAIN_AUTO=0
unset BLOOD_DB

# Use committed objects even for local builds. No upstream shell code runs.
repo=${PSYCHOSCRIPT_REPO:-}
if [[ -z $repo ]]; then
    if [[ ${BLOOD_OFFLINE:-} == 1 ]]; then
        echo 'Offline builds require PSYCHOSCRIPT_REPO pointing to a local clone.' >&2
        exit 1
    fi
    repo=$stage/source.git
    git init --quiet --bare "$repo"
    git -C "$repo" fetch --quiet --no-tags --depth=1 https://github.com/anomalyco/psychoscript.git "$pin"
fi
export GIT_NO_REPLACE_OBJECTS=1
if [[ ${BLOOD_OFFLINE:-} == 1 ]]; then export GIT_NO_LAZY_FETCH=1; fi
if [[ $(git -C "$repo" rev-parse --verify "$pin^{commit}") != "$pin" ]]; then
    echo "Expected PsychoScript revision $pin" >&2
    exit 1
fi

mkdir -p "$stage/psychoscript" "$stage/worker"
git -C "$repo" archive "$pin:blood/psychoscript" package.blood src | tar -xf - -C "$stage/psychoscript"
# Upstream stages regex as an ignored workspace member. Bind the same
# dependency to the compiler's locked, capability-free Blood package.
sed 's/name: "regex", caps: /name: "regex", source: .Blood, caps: /' \
    "$stage/psychoscript/package.blood" >"$stage/core-manifest"
mv "$stage/core-manifest" "$stage/psychoscript/package.blood"
cp -R "$src/package.blood" "$src/src" "$stage/worker/"
cp "$src/package.lock" "$stage/"
printf '%s\n' 'Workspace { members: ["worker", "psychoscript"], toolchain: "0.0.22" }' >"$stage/workspace.blood"

(
    cd "$stage"
    if [[ ${BLOOD_OFFLINE:-} == 1 ]]; then
        "$blood" pkg fetch --offline
    else
        "$blood" pkg fetch
    fi
    cmp "$src/package.lock" package.lock
    export BLOOD_OFFLINE=1
    if "$check"; then
        "$blood" check worker/src/
        "$blood" lint worker/src/
        "$blood" test --engine native worker/src/
    fi
    "$blood" build "$profile" worker.main -o "$stage/mcode-psycho"
    cmp "$src/package.lock" package.lock
)
mkdir -p -- "$(dirname -- "$out")"
pending=$(mktemp "$out.XXXXXXXX")
install -m 700 "$stage/mcode-psycho" "$pending"
mv -f -- "$pending" "$out"
pending=
printf 'Installed %s\n' "$out"
