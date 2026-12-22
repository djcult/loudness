"""Pull one packed PCM block at a time. PyAV objects stay in this module."""

from fractions import Fraction
from urllib.parse import urlsplit

import av

from .decoder import DecoderError, UrlRejected
from .pcm import PcmFormat


def _blocks(container, stream, offset_ms, seek):
    rate = stream.codec_context.sample_rate
    target = offset_ms * rate // 1000
    skip = target
    if seek:
        origin = stream.start_time or 0
        container.seek(origin + int(Fraction(target, rate) / stream.time_base), stream=stream)

    converter = None
    for frame in container.decode(stream):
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
            fmt = PcmFormat(rate, channels, pcm.format.bits)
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


def decode(uri: str, offset_ms: int):
    remote = urlsplit(uri).scheme in ("http", "https")
    options = ({"tls_verify": "1", "protocol_whitelist": "http,https,tcp,tls,crypto"}
               if remote else {"protocol_whitelist": "file"})
    # Retry from the beginning only before emitting any audio. Some HTTP
    # servers do not implement byte ranges, even for otherwise seekable FLAC.
    emitted = False
    for seek in ((True, False) if offset_ms else (False,)):
        try:
            with av.open(uri, timeout=(8, 3), options=options) as container:
                if not container.streams.audio:
                    raise DecoderError("No audio stream")
                stream = container.streams.audio[0]
                for block in _blocks(container, stream, offset_ms, seek):
                    emitted = emitted or bool(block[1])
                    yield block
                if emitted or not seek:
                    return
        except (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError):
            if emitted:
                raise DecoderError("Stream access lost during playback") from None
            raise UrlRejected("Stream URL expired or denied") from None
        except av.FFmpegError as exc:
            if not seek or emitted:
                # FFmpeg's original exception can contain a signed URL.
                raise DecoderError(f"PyAV decode failed ({type(exc).__name__})") from None
