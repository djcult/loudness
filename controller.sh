#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
export QOBUZPROXY_DATA_DIR="$PWD/.probe"
mkdir -p "$QOBUZPROXY_DATA_DIR"
controller="$QOBUZPROXY_DATA_DIR/controller.yaml"
if [ ! -e "$controller" ]; then
    cp controller.example.yaml "$controller"
fi
exec uv run python controller.py --controller-config "$controller" "$@"
