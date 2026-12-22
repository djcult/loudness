#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
export QOBUZPROXY_DATA_DIR="$PWD/.probe"
mkdir -p "$QOBUZPROXY_DATA_DIR"
config="$QOBUZPROXY_DATA_DIR/alsa.yaml"
if [ ! -e "$config" ]; then
    cp alsa.example.yaml "$config"
fi
exec uv run python qobuz.py --config "$config" ${1:+--device "$1"} --decoder "${LOUDNESS_DECODER:-pyav}"
