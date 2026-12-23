"""Standalone radio metadata probe: no ALSA, DSP or Qobuz connection."""

import argparse
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import av

from audio.pyav_decoder import _options
from sources import load_stations


def watch_pyav(url, seconds, emit=print):
    options = {**_options(urlsplit(url).scheme), "icy": "1"}
    # The diagnostic can also run behind an HTTP proxy; leave playback policy unchanged.
    options["protocol_whitelist"] += ",httpproxy"
    with av.open(url, options=options, timeout=(8, 5)) as container:
        snapshots = {}
        seen_side_data = set()
        seen_data = set()

        def snapshot(label, tags):
            tags = dict(tags)
            if label not in snapshots or tags != snapshots[label]:
                emit(f"  {label}: {tags or '(empty)'}")
                snapshots[label] = tags

        def check_tags():
            snapshot("container", container.metadata)
            for stream in container.streams.audio:
                snapshot(f"audio {stream.index}", stream.metadata)

        check_tags()
        if not container.streams.audio:
            emit("  No audio stream")
            return
        deadline = time.monotonic() + seconds
        for packet in container.demux():
            check_tags()
            if hasattr(packet, "iter_sidedata"):
                for side in packet.iter_sidedata():
                    if side.data_type in ("strings_metadata", "metadata_update"):
                        data = bytes(side)
                        entry = (side.data_type, data)
                        if entry not in seen_side_data:
                            seen_side_data.add(entry)
                            emit(f"  packet {side.data_type}: {data!r}")
            if packet.stream.type == "data" and packet.size:
                if packet.stream.index not in seen_data:
                    seen_data.add(packet.stream.index)
                    emit(f"  Data stream {packet.stream.index}: packets present "
                         "(possibly timed metadata; not decoded)")
            if time.monotonic() >= deadline:
                break
        emit("  PyAV observation finished (unchanged metadata is not proof of no updates).")


def read_exact(response, size, deadline):
    chunks = bytearray()
    while len(chunks) < size:
        if time.monotonic() >= deadline:
            raise TimeoutError
        chunk = response.read(min(size - len(chunks), 4096))
        if not chunk:
            raise EOFError
        chunks.extend(chunk)
    return bytes(chunks)


def check_icy(url, seconds, emit=print):
    """Independent HTTP check when the PyAV metadata dictionary is incomplete."""
    request = Request(url, headers={"Icy-MetaData": "1", "User-Agent": "Loudness/metadata-probe"})
    with urlopen(request, timeout=5) as response:
        headers = {key: val for key, val in response.headers.items() if key.lower().startswith("icy-")}
        emit(f"  ICY headers: {headers or '(none)'}")
        interval = response.headers.get("icy-metaint")
        if not interval:
            emit("  No ICY interval advertised (other metadata formats may exist).")
            return
        interval = int(interval)
        if not 0 < interval <= 1024 * 1024:
            emit("  Invalid or excessive ICY interval; skipping.")
            return
        deadline = time.monotonic() + seconds
        found = False
        try:
            while time.monotonic() < deadline:
                read_exact(response, interval, deadline)
                length = read_exact(response, 1, deadline)[0] * 16
                metadata = read_exact(response, length, deadline).rstrip(b"\0")
                if metadata:
                    try:
                        decoded = metadata.decode("utf-8")
                    except UnicodeDecodeError:
                        decoded = metadata.decode("latin-1")
                    emit(f"  Raw ICY packet: {decoded!r}")
                    found = True
                    if re.search(r"StreamTitle\s*=\s*['\"][^'\"]", decoded, re.I):
                        return
        except (EOFError, TimeoutError):
            pass
        if not found:
            emit("  ICY interval present, but no nonempty packet observed in this window.")


def main():
    root = Path(__file__).resolve().parents[1]
    default = root / "config/radio.yaml"
    if not default.exists():
        default = root / "config.example/radio.yaml"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("presets", nargs="*", help="Preset IDs (default: all)")
    parser.add_argument("--config", type=Path, default=default)
    parser.add_argument("--seconds", type=int, default=15, help="Observation seconds per preset (default: 15)")
    parser.add_argument("--icy-check", action="store_true", help="Also inspect raw ICY packets using a separate HTTP connection")
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    stations = load_stations(args.config)
    for key in args.presets:
        if key not in stations:
            parser.error(f"Unknown preset {key}; choices: {', '.join(stations)}")
    print(f"PyAV {av.__version__} · config: {args.config}", flush=True)
    for key in args.presets or stations:
        station = stations[key]
        print(f"\n{key}: {station.title}", flush=True)
        emit = lambda message: print(message, flush=True)
        try:
            watch_pyav(station.uri, args.seconds, emit)
        except Exception as exc:
            emit(f"  PyAV probe failed: {type(exc).__name__}")
        if args.icy_check:
            try:
                check_icy(station.uri, args.seconds, emit)
            except Exception as exc:
                emit(f"  Raw ICY probe failed: {type(exc).__name__}")


if __name__ == "__main__":
    main()
