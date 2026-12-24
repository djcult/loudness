#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
# Keep account credentials outside the checkout and user settings in config/.
export QOBUZPROXY_DATA_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/loudness"
mkdir -p "$QOBUZPROXY_DATA_DIR" "$PWD/config"
chmod 700 "$QOBUZPROXY_DATA_DIR"
if [ -f "$QOBUZPROXY_DATA_DIR/credentials.json" ]; then
    chmod 600 "$QOBUZPROXY_DATA_DIR/credentials.json"
fi

config="$PWD/config/alsa.yaml"
if [ ! -e "$config" ]; then
    cp config.example/alsa.yaml "$config"
fi
radio="$PWD/config/radio.yaml"
if [ ! -e "$radio" ]; then
    cp config.example/radio.yaml "$radio"
fi
dsp="$PWD/config/dsp.yaml"
if [ ! -e "$dsp" ]; then
    cp config.example/dsp.yaml "$dsp"
fi
infrared="$PWD/config/infrared.yaml"
if [ ! -e "$infrared" ]; then
    cp config.example/infrared.yaml "$infrared"
fi
logging="$PWD/config/logging.yaml"
if [ ! -e "$logging" ]; then
    cp config.example/logging.yaml "$logging"
fi
# Preserve the existing positional hw: device shorthand, then forward flags.
case "${1-}" in
    hw:*) device=$1; shift; set -- --device "$device" "$@" ;;
esac
for arg in "$@"; do
    if [ "$arg" = "--streamdeck" ]; then
        streamdeck="$PWD/config/streamdeck.yaml"
        if [ ! -e "$streamdeck" ]; then
            cp config.example/streamdeck.yaml "$streamdeck"
        fi
        exec uv run python main.py --config "$config" --radio "$radio" --dsp "$dsp" --infrared-config "$infrared" --logging-config "$logging" --streamdeck-config "$streamdeck" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
    fi
done
exec uv run python main.py --config "$config" --radio "$radio" --dsp "$dsp" --infrared-config "$infrared" --logging-config "$logging" --decoder "${LOUDNESS_DECODER:-pyav}" "$@"
