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
exec uv run python main.py --config "$config" --radio "$radio" --dsp "$dsp" ${1:+--device "$1"} --decoder "${LOUDNESS_DECODER:-pyav}"
