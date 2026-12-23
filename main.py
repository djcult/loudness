"""Integrated renderer and controller MVP (ADR-002)."""

import argparse
import asyncio
from pathlib import Path
import sys
import time
import uuid

import websockets
from qobuz_proxy.auth import QobuzAPIClient

from controller import Controller, DEFAULT_CONTROLLER_NAME, load_controller_name, read_commands
from qobuz import QobuzSource, create_app, loudness_factory
from audio.pcm import AlsaPcm
from audio.dsp import DspOutput, load_dsp
from sources import SourceManager, load_stations
from control_model import CommandResult
from player_control import PlayerController, QobuzMediaSource
from console import Console


def authenticated_client(app):
    # Read the validated identity from the pinned proxy's lifecycle.
    # This also works when the user signs in using the web UI after startup.
    api = app._api_client if app._auth_state["authenticated"] else None
    return api if api and api.user_auth_token else None


def controller_client(identity):
    # Separate token minting state and HTTP streaming session. Reuse only
    # credentials; never borrow the renderer's socket token or refresh state.
    api = QobuzAPIClient(identity.app_id, identity.app_secret)
    api.user_id = identity.user_id
    api.user_auth_token = identity.user_auth_token
    return api


def active_renderer_uuid(app):
    """Read the active local renderer's session UUID from the pinned proxy."""
    for speaker in getattr(app, "_speakers", ()):
        handler = speaker._playback_handler
        manager = speaker._ws_manager
        if handler and handler._active and manager:
            session_uuid = manager._session_uuid
            if isinstance(session_uuid, bytes) and len(session_uuid) == 16:
                return session_uuid
    return None


class ControllerService:
    def __init__(self, app, device_uuid, retry_seconds=5, poll_seconds=1, hidden=False, minimal_device=False, device_name=DEFAULT_CONTROLLER_NAME):
        self.app = app
        self.device_uuid = device_uuid
        self.device_name = device_name
        self.retry_seconds = retry_seconds
        self.poll_seconds = poll_seconds
        self.connection = None
        if hidden and minimal_device:
            raise ValueError("Select one controller experiment")
        self.hidden = hidden
        self.minimal_device = minimal_device
        self.connection_session = None

    async def connect(self, identity, session_uuid=None):
        if self.hidden and session_uuid is None:
            raise RuntimeError("Hidden controller requires an active renderer session")
        api = controller_client(identity)
        token = await api.get_ws_token()
        if not token:
            raise RuntimeError("Controller token unavailable")
        async with websockets.connect(token.endpoint, origin="https://play.qobuz.com",
                                      subprotocols=["qws"], ping_interval=25) as ws:
            controller = Controller(ws, control=True, device_uuid=self.device_uuid, device_name=self.device_name)
            await controller.join(token.jwt, device=not self.hidden, session_uuid=session_uuid,
                                  minimal_device=self.minimal_device)
            receiver = asyncio.create_task(controller.receive())
            joined = asyncio.create_task(controller.joined.wait())
            try:
                done, _ = await asyncio.wait((receiver, joined), timeout=15,
                                             return_when=asyncio.FIRST_COMPLETED)
                if receiver in done:
                    if (self.hidden or self.minimal_device) and not controller.joined.is_set():
                        print("Experimental join ended:", controller.join_diagnostics())
                    await receiver
                    return
                if joined not in done:
                    if self.hidden or self.minimal_device:
                        print("Experimental join timed out:", controller.join_diagnostics())
                    raise TimeoutError("Controller join timed out")
                if self.hidden and active_renderer_uuid(self.app) != session_uuid:
                    return
                self.connection_session = session_uuid
                self.connection = (identity, controller, api)
                if self.hidden:
                    print("Hidden controller joined the active renderer session (no device info sent).")
                if self.minimal_device:
                    print("Minimal controller joined (no type or audio capabilities sent).")
                print("Controller ready. Commands: queue, titles, refresh, play, pause, next, prev, reconnect, session-check, quit.")
                # Qobuz may disconnect at token expiry. Reconnect before expiry
                # with a new token and a fresh mirror (no queued commands).
                await asyncio.wait_for(receiver, max(1, token.exp_s - time.time() - 30))
            finally:
                self.connection = None
                self.connection_session = None
                for task in (receiver, joined):
                    task.cancel()
                await asyncio.gather(receiver, joined, return_exceptions=True)

    async def run(self):
        attempt = None
        identity = None
        session_uuid = None
        retry_at = 0
        loop = asyncio.get_running_loop()
        try:
            while True:
                current = authenticated_client(self.app)
                current_session = active_renderer_uuid(self.app) if self.hidden and current else None
                if current is not identity or current_session != session_uuid:
                    if attempt:
                        attempt.cancel()
                        await asyncio.gather(attempt, return_exceptions=True)
                    attempt = None
                    identity = current
                    session_uuid = current_session
                    retry_at = 0
                    if self.hidden and identity and session_uuid is None:
                        print("Hidden controller waiting. Select the configured Loudness renderer in the Qobuz app.")
                if attempt and attempt.done():
                    try:
                        attempt.result()
                    except Exception as exc:
                        print(f"Controller disconnected ({type(exc).__name__}). Playback remains available.")
                    else:
                        print("Controller disconnected. Playback remains available.")
                    attempt = None
                    retry_at = loop.time() + self.retry_seconds
                if (identity and (not self.hidden or session_uuid is not None)
                        and attempt is None and loop.time() >= retry_at):
                    attempt = asyncio.create_task(self.connect(identity, session_uuid))
                await asyncio.sleep(self.poll_seconds)
        finally:
            if attempt:
                attempt.cancel()
                await asyncio.gather(attempt, return_exceptions=True)

    def get_controller(self):
        if self.connection and self.connection[0] is authenticated_client(self.app):
            if self.hidden and self.connection_session != active_renderer_uuid(self.app):
                return None
            return self.connection[1]
        return None

    async def transport(self, action, position_ms=None):
        controller = self.get_controller()
        if controller is None:
            return CommandResult(False, "Controller unavailable. Playback can still be controlled from the Qobuz app.")
        try:
            return await controller.transport(action, position_ms)
        except Exception as exc:
            return CommandResult(False, f"Controller command failed ({type(exc).__name__}).")

    def session_check(self):
        renderer_uuid = active_renderer_uuid(self.app)
        controller = self.get_controller()
        session = controller.session if controller else None
        controller_uuid = (session.sessionUuid if session is not None
                           and session.HasField("sessionUuid") else None)
        print("Renderer session UUID:", "available" if renderer_uuid is not None else "unavailable")
        print("Controller session UUID:", "available" if controller_uuid and len(controller_uuid) == 16
              else "unavailable")
        if renderer_uuid is None or not controller_uuid or len(controller_uuid) != 16:
            print("Session comparison: unavailable — select the configured Loudness renderer and wait for controller join.")
        else:
            print("Session comparison:", "MATCH" if renderer_uuid == controller_uuid else "DIFFERENT")

    async def command(self, line):
        if line == "session-check":
            self.session_check()
            return
        if self.get_controller() is None:
            print("Controller unavailable. Playback can still be controlled from the Qobuz app.")
            return
        _, controller, api = self.connection
        try:
            if line == "reconnect":
                await controller.ws.close()
                return
            await controller.command(line, api)
        except Exception as exc:
            print(f"Controller command failed ({type(exc).__name__}). Try again when connected.")


async def orchestrate(app, service, interactive=True, sources=None, player=None):
    renderer = asyncio.create_task(app.run())
    worker = asyncio.create_task(service.run())
    endpoint = Console(player) if player else None
    observer = asyncio.create_task(player.observe()) if player else None

    async def command(line):
        try:
            if endpoint:
                await endpoint.command(line)
            else:
                await service.command(line)
        except Exception as exc:
            print(f"Source command failed ({type(exc).__name__}).")

    console = asyncio.create_task(read_commands(command)) if interactive else None
    try:
        if console:
            done, _ = await asyncio.wait((renderer, console), return_when=asyncio.FIRST_COMPLETED)
            if console in done:
                try:
                    if console.result():
                        app._shutdown_event.set()
                except Exception as exc:
                    print(f"Console unavailable ({type(exc).__name__}). Playback remains available.")
        await renderer
    finally:
        worker.cancel()
        tasks = [worker]
        if observer:
            observer.cancel()
            tasks.append(observer)
        if console:
            console.cancel()
            tasks.append(console)
        await asyncio.gather(*tasks, return_exceptions=True)
        if sources:
            await sources.shutdown()
        if not renderer.done():
            app._shutdown_event.set()
            await renderer


async def run(args):
    app = create_app(args.config, args.device, args.decoder, args.quiet_qobuz)
    # Stable across reconnects and display-name changes, distinct from renderer.
    device_uuid = uuid.uuid5(uuid.UUID(app._config.speakers[0].uuid), "Loudness Controller").bytes
    service = ControllerService(app, device_uuid, hidden=args.hidden_controller,
                                minimal_device=args.minimal_controller,
                                device_name=load_controller_name(args.controller_config))
    async def stop_qobuz():
        for speaker in list(app._speakers):
            player = speaker._player
            backend = speaker._backend
            if isinstance(backend, QobuzSource):
                # Invalidate pending upstream commands and report a normal stop.
                # A superseded upstream stop must still release the backend.
                if player:
                    player.invalidate_pending_commands()
                try:
                    if player:
                        await player.stop_playback()
                finally:
                    await backend.stop()

    dsp = load_dsp(args.dsp)
    pcm = DspOutput(AlsaPcm(args.device or app._config.speakers[0].audio_device), dsp)
    def renderer_session():
        for speaker in app._speakers:
            handler = speaker._playback_handler
            if handler and handler._active:
                return handler, handler._generation
        return None

    sources = SourceManager(pcm, load_stations(args.radio), stop_qobuz, renderer_session, dsp)
    def backend():
        return next((speaker._backend for speaker in app._speakers
                     if isinstance(speaker._backend, QobuzSource)), None)

    player = PlayerController(sources, QobuzMediaSource(sources, service, backend))
    print("Sources: qobuz, radio <preset>, radio (list presets), source (current source), state.")
    dsp.command("dsp")
    with loudness_factory(app, args.device, args.decoder, sources):
        await orchestrate(app, service, interactive=sys.stdin.isatty(), sources=sources, player=player)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--device")
    parser.add_argument("--radio", type=Path, default=Path("radio.example.yaml"))
    parser.add_argument("--dsp", type=Path, default=Path("dsp.example.yaml"))
    parser.add_argument("--controller-config", type=Path, default=Path("controller.example.yaml"))
    parser.add_argument("--decoder", choices=("pyav", "flac"), default="pyav")
    parser.add_argument("--quiet-qobuz", action="store_true", help="Hide qobuz-proxy debug and info logs")
    controller_mode = parser.add_mutually_exclusive_group()
    controller_mode.add_argument("--hidden-controller", action="store_true",
                                 help="Experiment: explicit session join without controller device info")
    controller_mode.add_argument("--minimal-controller", action="store_true",
                                 help="Experiment: account join with only UUID and name")
    asyncio.run(run(parser.parse_args()))
