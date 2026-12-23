#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
export QOBUZPROXY_DATA_DIR="$PWD/.probe"
exec uv run python controller.py "$@"
