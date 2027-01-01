"""Pull one packed PCM block at a time. PyAV objects stay in this module."""

import errno
import logging
import os
import ssl
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit

import av

from .bitrate import PacketBitrate
from .decoder import DEFAULT_READ_TIMEOUT_SECONDS, DecoderError, UrlRejected
from .pcm import PcmFormat


log = logging.getLogger(__name__)


def _source_info(codec):
    name = codec.name
    bits = None
    if name == "flac":
        # FFmpeg exposes native FLAC STREAMINFO as 34 bytes of extradata.
        extra = codec.extradata or b""
        if len(extra) == 34:
            bits = ((int.from_bytes(extra[10:18], "big") >> 36) & 31) + 1
        elif len(extra) >= 42 and extra[:4] == b"fLaC":
            from .decoder import parse_streaminfo
            try:
                bits = parse_streaminfo(extra).bits_per_sample
            except DecoderError:
                pass
    return name, bits, codec.bit_rate or None


def _measured_frames(container, stream, meter):
    # Only live radio uses explicit demux. The same decoder produces the PCM.
    for packet in container.demux(stream):
        frames = packet.decode()
        if packet.size:
            seconds = (float(packet.duration * packet.time_base)
                       if packet.duration and packet.time_base else 0.0)
            if seconds <= 0:
                seconds = sum(frame.samples / frame.sample_rate
                              for frame in frames if frame.sample_rate)
            meter.add(packet.size, seconds)
        yield from frames


def _blocks(container, stream, offset_ms, seek, measure_bitrate=False):
    rate = stream.codec_context.sample_rate
    target = offset_ms * rate // 1000
    skip = target
    if seek:
        origin = stream.start_time or 0
        container.seek(origin + int(Fraction(target, rate) / stream.time_base), stream=stream)

    name, bits, bitrate = _source_info(stream.codec_context)
    converter = None
    meter = PacketBitrate() if measure_bitrate else None
    decoded = (_measured_frames(container, stream, meter) if meter is not None
               else container.decode(stream))
    for frame in decoded:
        if seek:
            # A backwards seek returns a packet boundary. Trim in sample units.
            if frame.pts is None or not frame.time_base:
                return
            start = round((frame.pts * frame.time_base - origin * stream.time_base) * rate)
            if start > target:
                return
            skip = target - start
            seek = False
        if frame.sample_rate != rate or frame.layout.nb_channels not in (1, 2):
            raise DecoderError("Unsupported rate change or channel layout")

        if frame.format.name in ("s16", "s32"):
            frames = (frame,)
        elif stream.codec_context.name == "flac":
            raise DecoderError("Unexpected FLAC sample format")
        else:
            # e.g. planar float MP3. Keep rate and channel layout unchanged.
            if converter is None:
                converter = av.AudioResampler(format="s32", layout=frame.layout, rate=rate)
            frames = converter.resample(frame)

        for pcm in frames:
            channels = pcm.layout.nb_channels
            fmt = PcmFormat(rate, channels, pcm.format.bits, source_codec=name,
                            source_bits=bits, source_bitrate=bitrate,
                            measured_bitrate=meter.bitrate if meter is not None else None)
            if skip >= pcm.samples:
                skip -= pcm.samples
                # Return control between discarded frames so a long forward
                # skip on a non-range HTTP server remains cancellable.
                yield fmt, b""
                continue
            stride = channels * pcm.format.bytes
            # Planes may include allocator padding. FFmpeg already left-aligns
            # 24-bit FLAC in S32, so ALSA must not pack those samples again.
            data = bytes(memoryview(pcm.planes[0])[skip * stride:pcm.samples * stride])
            skip = 0
            yield fmt, data


def _options(scheme: str):
    if scheme not in ("http", "https"):
        return {"protocol_whitelist": "file"}
    options = {"tls_verify": "1", "protocol_whitelist": "http,https,tcp,tls,crypto"}
    # Bundled FFmpeg may not discover Python's CA bundle by itself. Include
    # HTTP here as the server may redirect to HTTPS.
    bundle = os.environ.get("SSL_CERT_FILE") or ssl.get_default_verify_paths().cafile
    if not bundle and Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        bundle = "/etc/ssl/certs/ca-certificates.crt"
    if bundle:
        options["ca_file"] = bundle
    return options


def decode(uri: str, offset_ms: int, *, measure_bitrate=False,
           read_timeout_seconds=DEFAULT_READ_TIMEOUT_SECONDS):
    scheme = urlsplit(uri).scheme
    options = _options(scheme)
    # Retry from the beginning only before emitting any audio. Some HTTP
    # servers do not implement byte ranges, even for otherwise seekable FLAC.
    emitted = False
    for seek in ((True, False) if offset_ms else (False,)):
        stage = "open"
        try:
            # Metadata is advisory: malformed ICY text must not prevent PCM decoding.
            with av.open(uri, timeout=(8, read_timeout_seconds), options=options,
                         metadata_errors="replace") as container:
                if not container.streams.audio:
                    raise DecoderError("No audio stream")
                stream = container.streams.audio[0]
                stage = "seek" if seek else "decode"
                for block in _blocks(container, stream, offset_ms, seek, measure_bitrate):
                    stage = "decode"
                    emitted = emitted or bool(block[1])
                    yield block
                if emitted or not seek:
                    return
        except UnicodeDecodeError as exc:
            log.error("PyAV %s %s Unicode decoding failed: encoding=%s bytes=%d:%d",
                      av.__version__, stage, exc.encoding, exc.start, exc.end)
            raise
        except (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError):
            if emitted:
                raise DecoderError("Stream access lost during playback") from None
            raise UrlRejected("Stream URL expired or denied") from None
        except av.FFmpegError as exc:
            if not seek or emitted:
                # Do not log FFmpeg's filename, message or log: any may contain a signed URL.
                source = scheme if scheme in ("http", "https") else "file"
                detail = errno.errorcode.get(exc.errno, "FFmpeg")
                trust = ""
                if source != "file":
                    trust = ", CA=explicit" if "ca_file" in options else ", CA=system"
                raise DecoderError(
                    f"PyAV {av.__version__} {source} {stage} failed "
                    f"({type(exc).__name__}, errno={exc.errno} {detail}{trust})"
                ) from None
