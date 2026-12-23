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
radio="$QOBUZPROXY_DATA_DIR/radio.yaml"
if [ ! -e "$radio" ]; then
    cp radio.example.yaml "$radio"
fi
dsp="$QOBUZPROXY_DATA_DIR/dsp.yaml"
if [ ! -e "$dsp" ]; then
    cp dsp.example.yaml "$dsp"
fi
# Preserve the existing positional hw: device shorthand, then forward flags.
case "${1-}" in
    hw:*) device=$1; shift; set -- --device "$device" "$@" ;;
esac
for arg in "$@"; do
    if [ "$arg" = "--streamdeck" ]; then
        streamdeck="$QOBUZPROXY_DATA_DIR/streamdeck.yaml"
        if [ ! -e "$streamdeck" ]; then
            cp streamdeck.example.yaml "$streamdeck"
        fi
        exec uv run --extra streamdeck python main.py --config "$config" --radio "$radio" --dsp "$dsp" --streamdeck-config "$streamdeck" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
    fi
done
exec uv run python main.py --config "$config" --radio "$radio" --dsp "$dsp" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
