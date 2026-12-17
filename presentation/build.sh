#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.local/slides"
export PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD/tmp"
out="$(realpath ../../presentation)"
if [[ "${1:-}" == --test ]]; then out="$PWD/test-build"; fi
env/bin/python ../../presentation/build.py "$@"
bash ../../presentation/render.sh "$out/archive.pptx"

env/bin/python ../../presentation/check.py "$out"
