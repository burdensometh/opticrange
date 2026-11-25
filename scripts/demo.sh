#!/usr/bin/env sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
state=${1:-"$root/var/demo-state"}
mkdir -p "$state"
python3 -m opticrange validate "$root/examples/continuous-v1.json"
python3 -m opticrange run "$root/examples/continuous-v1.json" --state "$state"
python3 -m opticrange inspect "$state"
