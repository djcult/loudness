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
controller="$QOBUZPROXY_DATA_DIR/controller.yaml"
if [ ! -e "$controller" ]; then
    cp controller.example.yaml "$controller"
fi
# Preserve the existing positional hw: device shorthand, then forward flags.
case "${1-}" in
    hw:*) device=$1; shift; set -- --device "$device" "$@" ;;
esac
exec uv run python main.py --config "$config" --radio "$radio" --dsp "$dsp" --controller-config "$controller" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
