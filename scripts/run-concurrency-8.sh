#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf '%s\n' 'scripts/run-concurrency-8.sh --site site.env'
    printf '%s\n' 'Run two concurrency-8 comparisons at MBT 8192 and save the logs under runs/.'
}

if [[ $# -eq 1 && $1 == --help ]]; then
    usage
    exit 0
fi
if [[ $# -ne 2 || $1 != --site || ! -f $2 || ! -r $2 ]]; then
    usage >&2
    exit 2
fi

root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
site=$2
mkdir -p -- "$root/.runtime" "$root/runs"
job=$(mktemp -d "$root/runs/concurrency-8-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
trap 'status=$?; printf "%s\n" "$status" > "$job/controller.exit.pending"; mv -T "$job/controller.exit.pending" "$job/controller.exit"' EXIT

harness="$job/harness"
mkdir -- "$harness"
cp -a -- "$root/reproduce.sh" "$root/scripts" "$root/cases" "$harness/"
# Use the archived benchmark patch and share the regular runtime cache and run lock.
GIT_CEILING_DIRECTORIES="$job" git -C "$harness" apply --no-index -- "$root/scripts/concurrency-8.patch"
ln -s -- "$root/.runtime" "$harness/.runtime"
ln -s -- "$root/runs" "$harness/runs"

printf 'Comparison logs in %s\n' "$job"
for round in 1 2; do
    log="$job/round-$round.log"
    printf 'Round %s log %s\n' "$round" "$log"
    status=0
    "$harness/reproduce.sh" --site "$site" --concurrency-8 > "$log" 2>&1 || status=$?
    printf '%s\n' "$status" > "$job/round-$round.exit"
    run=$(sed -n '/^Artifacts are in /{s///;p;q;}' "$log")
    if [[ "$run" == "$harness/runs/"* && -d "$run" ]]; then
        realpath -- "$run" > "$job/round-$round.run"
    fi
    if (( status != 0 )); then
        printf 'Round %s exited with status %s. See %s\n' "$round" "$status" "$log" >&2
        exit "$status"
    fi
    if [[ ! -s "$job/round-$round.run" ]]; then
        printf 'Round %s has no run directory. See %s\n' "$round" "$log" >&2
        exit 1
    fi
done
