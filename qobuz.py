"""Qobuz Connect source for the Loudness ALSA experiment."""

import asyncio
import logging
import shutil
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from qobuz_proxy import QobuzProxy, __version__, load_config, speaker as upstream_speaker
from qobuz_proxy.backends import AudioBackend, BackendFactory, BackendTrackMetadata, PlaybackState
from qobuz_proxy.playback.command_handler import (
    PlaybackCommandHandler, MSG_TYPE_SET_ACTIVE, MSG_TYPE_SET_STATE, _is_sentinel,
)

from audio.decoder import UrlRejected
from audio.pcm import AlsaPcm
from audio.player import AudioPlayer, PlayableResource
from control_model import Status, Track
from diagnostics import configure_logging, load_logging_settings

log = logging.getLogger("loudness")


class QobuzSource(AudioBackend):
    """Translate upstream transport commands to one exclusive playback task."""

    def __init__(self, name, player, refresh, allowed=lambda: True):
        super().__init__(name)
        self.player = player
        self.refresh = refresh
        self.allowed = allowed
        self._task = None
        self._lock = asyncio.Lock()
        self._resource = None
        self._track_id = None
        self._metadata = None

    @property
    def supports_gapless(self) -> bool:
        return self.player.decoder == "pyav"

    @staticmethod
    def _resource_for(url, metadata):
        return PlayableResource(
            uri=url, title=metadata.title, artist=metadata.artist, duration_ms=metadata.duration_ms
        )

    async def set_next_track(self, url, metadata, queue_item_id=0) -> bool:
        if not self.allowed() or not self.supports_gapless or self._state != PlaybackState.PLAYING:
            return False
        resource = self._resource_for(url, metadata)

        def transition():
            self._resource = resource
            self._track_id = metadata.track_id
            self._metadata = metadata
            log.info("Gapless: switching to %s (item %s)", resource.title, queue_item_id)
            self._notify_next_track_started()

        self.player.queue_next(resource, transition)
        log.debug("Gapless: armed track %s (item %s)", metadata.track_id, queue_item_id)
        return True

    async def clear_next_track(self):
        self.player.clear_next()

    async def connect(self) -> bool:
        self._is_connected = True
        return True

    async def disconnect(self) -> None:
        await self.stop()
        self._is_connected = False

    async def _cancel(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _start(self, offset_ms):
        if not self.allowed():
            raise RuntimeError("Qobuz source is not selected")
        ready = asyncio.get_running_loop().create_future()
        self._notify_state_change(PlaybackState.LOADING)

        def started():
            self._notify_state_change(PlaybackState.PLAYING)
            if not ready.done():
                ready.set_result(None)

        async def stream():
            try:
                try:
                    await self.player.play(self._resource, offset_ms, started)
                except UrlRejected:
                    log.info("Requesting fresh URL for track %s", self._track_id)
                    fresh = await self.refresh(self, self._track_id)
                    if not fresh:
                        raise RuntimeError("Could not renew stream URL")
                    self._resource = replace(self._resource, uri=fresh)
                    await self.player.play(self._resource, offset_ms, started)
            except Exception as exc:
                self.player.clear_next()
                self._notify_state_change(PlaybackState.ERROR)
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    log.error("Playback failed: %s", exc)
                    self._notify_playback_error(str(exc))
            else:
                self.player.clear_next()
                self._notify_state_change(PlaybackState.STOPPED)
                self._notify_track_ended()

        self._task = asyncio.create_task(stream())
        try:
            # A bad URL or busy device must not wedge upstream's transport lock.
            await asyncio.wait_for(ready, 30)
        except (Exception, asyncio.CancelledError):
            await self._cancel()
            self._notify_state_change(PlaybackState.ERROR)
            raise

    async def play(self, url: str, metadata: BackendTrackMetadata) -> None:
        async with self._lock:
            if not self.allowed():
                raise RuntimeError("Qobuz source is not selected")
            await self._cancel()
            self.player.clear_next()
            self._track_id = metadata.track_id
            self._metadata = metadata
            self._resource = self._resource_for(url, metadata)
            log.info("Qobuz: %s — %s (track %s)", metadata.artist, metadata.title, self._track_id)
            await self._start(0)

    async def pause(self) -> None:
        async with self._lock:
            if self._state == PlaybackState.PLAYING:
                await self._cancel()
                self._notify_state_change(PlaybackState.PAUSED)

    async def resume(self) -> bool:
        async with self._lock:
            if not self.allowed() or self._state != PlaybackState.PAUSED:
                return False
            try:
                await self._start(self.player.position_ms)
                return True
            except Exception as exc:
                self._notify_playback_error(str(exc))
                return False

    async def seek(self, position_ms: int) -> None:
        async with self._lock:
            if not self.allowed() or self._state not in (PlaybackState.PAUSED, PlaybackState.PLAYING):
                return
            # Upstream's ordinary seek() leaves a one-second tail, but its
            # start/resume handoff calls the backend directly with the raw
            # position. Apply the same bound here too when duration is known.
            target = max(0, position_ms)
            duration = self._resource.duration_ms if self._resource else 0
            if duration > 0:
                target = min(target, max(0, duration - 1000))
            if target != position_ms:
                log.debug("Qobuz seek bounded: track=%s requested=%dms target=%dms duration=%dms",
                         self._track_id, position_ms, target, duration)
            await self._cancel()
            self.player.position_ms = target
            if self._state != PlaybackState.PAUSED:
                try:
                    await self._start(target)
                except Exception as exc:
                    # A failed seek has already stopped the old stream. Keep
                    # upstream's player state in sync so the next Play may retry.
                    log.error("Qobuz seek failed: track=%s requested=%dms target=%dms duration=%dms (%s)",
                              self._track_id, position_ms, target, duration, type(exc).__name__)
                    self._notify_playback_error(str(exc))
                    raise

    async def stop(self, *, next_track_id=None) -> None:
        async with self._lock:
            await self._cancel()
            self.player.clear_next()
            self._resource = self._track_id = self._metadata = None
            self.player.position_ms = 0
            self._notify_state_change(PlaybackState.STOPPED)

    def local_state(self):
        """Read renderer facts without installing or replacing upstream callbacks."""
        status = Status(self._state.name.lower())
        meta = self._metadata
        track = (Track(str(meta.track_id), meta.title, meta.artist, meta.album,
                       meta.artwork_url, meta.duration_ms or None, meta.sample_rate or None,
                       meta.bit_depth or None) if meta else None)
        fmt = self.player.audio_format if track and status in (Status.PLAYING, Status.PAUSED) else None
        return status, track, self.player.position_ms if track else None, fmt

    async def get_position(self) -> int:
        return self.player.position_ms

    async def get_state(self) -> PlaybackState:
        return self._state

    async def set_volume(self, level: int) -> None:
        # Fixed output. The amplifier controls listening level.
        pass

    async def get_volume(self) -> int:
        return 100


def playback_config(path: Path):
    config = load_config(path)
    if len(config.speakers) != 1:
        raise SystemExit("Configure exactly one Loudness speaker")
    sc = config.speakers[0]
    # Existing play.sh installs have a persisted stub speaker. Preserve its UUID.
    if sc.backend_type == "stub":
        sc.backend_type = "local"
        if sc.audio_device == "default":
            sc.audio_device = "loudness"
    if sc.audio_device == "loudness":
        sc.audio_device = "hw:Interface,0"
    if sc.backend_type != "local" or not sc.audio_device.startswith("hw:"):
        raise SystemExit("Expected backend: local and an explicit hw: audio_device")
    sc.audio_fixed_volume = True
    if not sc.fixed_volume:
        raise RuntimeError("Qobuz Proxy did not enable fixed volume")
    return config


def source_command_handler(sources):
    """Scope source selection to renderer SET_STATE arrival, before async loading."""
    class SourcePlaybackCommandHandler(PlaybackCommandHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._stop_revision = 0
            self._diagnostic_timer = None
            self._diagnostic_previous = None
            self._diagnostic_warning = None

        def _cancel_diagnostic(self):
            if self._diagnostic_timer is not None:
                self._diagnostic_timer.cancel()
                self._diagnostic_timer = None

        def _observe_state(self, state, playing, generation, epoch):
            # Observe wire intent only; never issue transport commands.
            if not self._active:
                return
            if playing not in (1, 2, 3) and not state.HasField("currentQueueItem"):
                return
            self._cancel_diagnostic()
            if state.HasField("currentQueueItem") and _is_sentinel(state.currentQueueItem):
                self._diagnostic_previous = None
                return
            previous = self._diagnostic_previous
            track = (str(state.currentQueueItem.trackId) if state.HasField("currentQueueItem")
                     else previous[0] if previous else None)
            position = state.currentPosition if state.HasField("currentPosition") else None
            version = ((state.queueVersion.major, state.queueVersion.minor)
                       if state.HasField("queueVersion") else None)
            self._diagnostic_previous = (track, position, version)
            if playing not in (2, 3):
                return
            if (playing == 3 and previous and track and track != previous[0]
                    and version and previous[2] and version[0] != previous[2][0]
                    and position and position == previous[1]):
                log.warning("Qobuz suspicious paused queue transition: previous_track=%s "
                            "track=%s previous_queue=%s queue=%s repeated_position=%sms",
                            previous[0], track, previous[2], version, position)

            def check():
                self._diagnostic_timer = None
                if (not self._active or self._generation != generation
                        or sources.epoch != epoch or sources.active != "qobuz"):
                    return
                renderer = self.player.state
                backend = self.player.backend
                if not isinstance(backend, QobuzSource):
                    return
                audio = backend.local_state()[0].name
                mismatch = ((playing == 3 and renderer == PlaybackState.STOPPED and track)
                            or (playing == 2 and (renderer != PlaybackState.PLAYING
                                                 or audio != "PLAYING")))
                key = (playing, track, version, renderer, audio)
                if mismatch and key != self._diagnostic_warning:
                    self._diagnostic_warning = key
                    log.warning("Qobuz state mismatch after 3s: requested=%s renderer=%s "
                                "audio=%s track=%s queue=%s requested_position=%s",
                                "PLAYING" if playing == 2 else "PAUSED",
                                renderer.name, audio, track, version, position)
                elif not mismatch:
                    self._diagnostic_warning = None

            self._diagnostic_timer = asyncio.get_running_loop().call_later(3, check)

        def note_disconnected(self):
            self._cancel_diagnostic()
            self._diagnostic_previous = self._diagnostic_warning = None
            super().note_disconnected()
            if sources.active in ("radio", "capture", "switching"):
                # Upstream also uses this reset on connection establishment.
                log.debug("Qobuz renderer ownership reset: source=%s generation=%s",
                         sources.active, self._generation)

        def dispatch_message(self, msg_type, message):
            if msg_type == MSG_TYPE_SET_ACTIVE and message.HasField("srvrRndrSetActive"):
                self._cancel_diagnostic()
                self._diagnostic_previous = self._diagnostic_warning = None
                task = super().dispatch_message(msg_type, message)
                if sources.active in ("radio", "capture", "switching"):
                    log.debug("Qobuz renderer SET_ACTIVE: active=%s generation=%s source=%s",
                             self._active, self._generation, sources.active)
                return task
            if msg_type != MSG_TYPE_SET_STATE or not message.HasField("srvrRndrSetState"):
                return super().dispatch_message(msg_type, message)
            state = message.srvrRndrSetState
            playing = state.playingState if state.HasField("playingState") else None
            if playing in (1, 3):
                self._stop_revision += 1
            revision = self._stop_revision
            epoch = sources.epoch
            generation = self._generation
            mode = sources.active
            active = self._active
            self._observe_state(state, playing, generation, epoch)
            if mode in ("radio", "capture", "switching"):
                item = ("empty" if _is_sentinel(state.currentQueueItem) else "present"
                        ) if state.HasField("currentQueueItem") else "absent"
                intent = {1: "STOPPED", 2: "PLAYING", 3: "PAUSED", None: "unspecified"}.get(playing, playing)
                log.debug("Qobuz renderer SET_STATE: intent=%s item=%s loaded=%s active=%s "
                         "generation=%s source=%s epoch=%s",
                         intent, item, self.player.current_track is not None, active,
                         generation, mode, epoch)

            def valid():
                return (self._active and self._generation == generation
                        and self._stop_revision == revision
                        and sources.epoch == epoch)

            async def dispatch():
                if sources.epoch != epoch:
                    if mode in ("radio", "capture", "switching") and playing == 2:
                        log.debug("Qobuz takeover ignored: source epoch changed.")
                    return
                if mode in ("radio", "capture") and playing == 2:
                    if not active:
                        log.debug("Qobuz takeover ignored: Loudness renderer is inactive.")
                        return
                    if state.HasField("currentQueueItem") and _is_sentinel(state.currentQueueItem):
                        log.debug("Qobuz takeover ignored: empty queue item.")
                        return
                    if not state.HasField("currentQueueItem") and self.player.current_track is None:
                        log.debug("Qobuz takeover ignored: no current track.")
                        return
                    if not await sources.remote_play(epoch, (self, generation), valid):
                        return
                elif mode == "switching" and playing == 2:
                    log.debug("Qobuz takeover ignored: local source handover in progress.")
                    return
                await self.handle_message(msg_type, message, generation)

            return asyncio.create_task(dispatch())

    return SourcePlaybackCommandHandler


@contextmanager
def loudness_factory(app: QobuzProxy, device: str | None = None, decoder="pyav", sources=None):
    """Scope the upstream 1.9.0 speaker factory override to this app's lifetime."""
    if __version__ != "1.9.0" or getattr(upstream_speaker, "BackendFactory", None) is not BackendFactory:
        raise RuntimeError("Unexpected Qobuz Proxy factory or version. Check the integration tests.")

    async def refresh(source, track_id):
        for speaker in app._speakers:
            if speaker._backend is source:
                return await speaker._metadata_service.refresh_streaming_url(track_id)
        return None

    class LoudnessBackendFactory(BackendFactory):
        @classmethod
        async def create_from_config(cls, config):
            backend = config.backend
            if backend.type != "local" or not backend.local.device.startswith("hw:"):
                return await super().create_from_config(config)
            if not backend.local.fixed_volume:
                raise RuntimeError("Loudness requires fixed volume")
            output = sources.pcm if sources else AlsaPcm(device or backend.local.device)
            allowed = sources.qobuz_allowed if sources else lambda: True
            return QobuzSource(config.device.name, AudioPlayer(output, decoder), refresh, allowed)

    # Speaker imports its own reference. Leave the global backend registry alone.
    upstream_speaker.BackendFactory = LoudnessBackendFactory
    original_handler = upstream_speaker.PlaybackCommandHandler
    if sources:
        upstream_speaker.PlaybackCommandHandler = source_command_handler(sources)
    try:
        yield LoudnessBackendFactory
    finally:
        upstream_speaker.BackendFactory = BackendFactory
        upstream_speaker.PlaybackCommandHandler = original_handler


def create_app(config_path: Path, device: str | None, decoder: str, quiet_qobuz=False,
               *, logging_config=None, log_level=None, qobuz_log_level=None):
    if decoder == "flac" and not shutil.which("flac"):
        raise SystemExit("Install the flac command first (sudo apt install flac).")
    if device is not None and not device.startswith("hw:"):
        raise SystemExit("Use an explicit ALSA hw: device, e.g. hw:Interface,0")
    configure_logging(load_logging_settings(logging_config), log_level=log_level,
                      qobuz_log_level=qobuz_log_level, quiet_qobuz=quiet_qobuz)
    config = playback_config(config_path)
    log.warning("ALSA %s at fixed full digital level. Set volume on the amplifier.",
                device or config.speakers[0].audio_device)
    app = QobuzProxy(config)
    log.info("Decoder: %s", decoder)
    return app
