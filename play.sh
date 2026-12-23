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
# Preserve the existing positional hw: device shorthand, then forward flags.
case "${1-}" in
    hw:*) device=$1; shift; set -- --device "$device" "$@" ;;
esac
exec uv run python qobuz.py --config "$config" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
