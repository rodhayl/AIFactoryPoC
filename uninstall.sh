#!/bin/sh
# Linux entry point; does not use sudo or modify the global Python environment.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec python3 -I -B "$ROOT/scripts/local_install.py" uninstall "$@"
