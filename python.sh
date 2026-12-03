#!/bin/sh
# Stable interpreter for maintenance commands; keeps the managed runtime locked.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec python3 -I -B "$ROOT/scripts/local_install.py" python "$@"
