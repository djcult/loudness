#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
export QOBUZPROXY_DATA_DIR="$PWD/.probe"
mkdir -p "$QOBUZPROXY_DATA_DIR"
config="$QOBUZPROXY_DATA_DIR/config.yaml"
if [ ! -e "$config" ]; then
    cp probe.example.yaml "$config"
fi
exec uv run python probe.py --config "$config"
