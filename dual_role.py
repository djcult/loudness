"""Isolated experimental renderer/controller on one upstream WebSocket."""

import asyncio
from collections import Counter
from contextlib import contextmanager

from qobuz_proxy import speaker as upstream_speaker
from qobuz_proxy.connect.protocol import MessageType
from qobuz_proxy.proto import envelope, payload
from qobuz_proxy.connect.ws_manager import WsManager

from controller import Controller, read_commands
from qobuz import create_app, loudness_factory


def controller_join(info):
    msg = payload.QConnectMessage(messageType=61)
    msg.ctrlSrvrJoinSession.deviceInfo.CopyFrom(info)
    # Match the known working shared-UUID controller join: omit sessionUuid.
    # The renderer socket already subscribed to its local session channel.
    return msg


def append_join(codec, frame, *, add_controller):
    """Reuse the exact renderer join produced by upstream, including its ID."""
    size, offset = codec._decode_varint(frame, 1)
    outer = envelope.Payload.FromString(frame[offset:offset + size])
    batch = payload.QConnectBatch.FromString(outer.payload)
    renderer = next(msg.rndrSrvrJoinSession for msg in batch.messages
                    if msg.HasField("rndrSrvrJoinSession"))
    info = renderer.deviceInfo.__class__()
    info.CopyFrom(renderer.deviceInfo)
    if add_controller:
        batch.messages.append(controller_join(info))
        outer.payload = batch.SerializeToString()
        frame = codec._pack_frame(MessageType.PAYLOAD, outer.SerializeToString())
    return frame, info


class SharedSocketController(Controller):
    """Controller protocol only; upstream owns the receive loop and socket."""

    def __init__(self, manager, control=False):
        super().__init__(None, control=control, device_uuid=manager._device_uuid)
        self.manager = manager
        self.codec = manager._codec
        self.socket = manager._ws
        self.session_uuid = manager._session_uuid
        self.expected_session_uuid = self.session_uuid
        self.experimental_join = True
        self.info = None
        self.sent = False
        self.failed = False
        self.inbound = Counter()

    def current_connection(self):
        return (self.manager._ws is self.socket and self.socket is not None
                and self.manager._session_uuid == self.session_uuid
                and self.manager.is_connected)

    async def send(self, message):
        def encode():
            batch = payload.QConnectBatch(messagesTime=self.codec._now_ms(),
                                          messagesId=self.codec._next_batch_id())
            batch.messages.append(message)
            return self.codec.encode_payload(batch.SerializeToString())
        # Encode under the renderer's send lock: one ID sequence on one socket.
        if not await self.manager._encode_and_send(encode, allowed=self.current_connection):
            raise RuntimeError("Renderer socket no longer available")

    async def transport(self, action, position_ms=None):
        from control_model import CommandResult
        if not self.current_connection() or not self.manager.is_renderer_active or self.failed:
            return CommandResult(False, "Renderer not confirmed active on the shared connection.")
        return await super().transport(action, position_ms)

    def show_status(self):
        print("Dual role:", "rejected" if self.failed else "joined" if self.joined.is_set()
              else "waiting for session confirmation" if self.sent else "waiting for renderer activation",
              "· renderer active:", self.manager.is_renderer_active)
        print("Inbound message type counts:", dict(sorted(self.inbound.items())))


def dual_role_manager(mode, control=False):
    if mode not in ("batch", "after"):
        raise ValueError("Select batch or after")

    class DualRoleManager(WsManager):
        probe = None

        async def _send_join_session(self):
            # Capture upstream's actual join, including negotiated quality,
            # fixed volume, UUID, and every other renderer field.
            probe = self.probe = SharedSocketController(self, control)
            original = self._codec.encode_join_session
            previous_override = self._codec.__dict__.get("encode_join_session")

            def encode(*args, **kwargs):
                frame, probe.info = append_join(self._codec, original(*args, **kwargs),
                                                add_controller=mode == "batch")
                return frame

            self._codec.encode_join_session = encode
            try:
                await super()._send_join_session()
            finally:
                if previous_override is None:
                    del self._codec.encode_join_session
                else:
                    self._codec.encode_join_session = previous_override
            if mode == "batch" and probe.info is not None:
                probe.sent = True
                print("Dual role: renderer and controller joins sent in the same batch.")

        async def _handle_payload(self, decoded):
            # Keep the original dispatch and all its renderer handlers. The
            # experiment only observes controller messages; no second reader.
            await super()._handle_payload(decoded)
            probe = self.probe
            if probe is None or not probe.current_connection() or not decoded.payload:
                return
            batch = self._codec.decode_qconnect_batch(decoded.payload)
            if not batch:
                return
            for msg in batch.messages:
                probe.inbound[msg.messageType] += 1

            try:
                if mode == "after" and not probe.sent and probe.info is not None and self.is_renderer_active:
                    await probe.send(controller_join(probe.info))
                    probe.sent = True
                    print("Dual role: controller join sent on the active renderer socket.")
                if not probe.sent or probe.failed:
                    return
                for msg in batch.messages:
                    # Existing renderer messages (41, 43 etc.) remain entirely
                    # handled by upstream. Ignore unsolicited prejoin queue
                    # updates until the server confirms the controller role.
                    if msg.messageType in (1, 81, 82, 83, 85, 86, 88, 89, 90, 91, 92,
                                           93, 94, 95, 96, 102, 103, 104, 105):
                        if msg.messageType in (1, 81, 83) or probe.joined.is_set():
                            await probe.handle(msg)
            except Exception as exc:
                probe.failed = True
                print(f"Dual role experiment failed ({type(exc).__name__}). Renderer dispatch remains enabled.")
                probe.show_status()

    return DualRoleManager


@contextmanager
def install_dual_role(mode, control=False):
    original = upstream_speaker.WsManager
    if original is not WsManager:
        raise RuntimeError("Unexpected upstream WebSocket manager")
    upstream_speaker.WsManager = dual_role_manager(mode, control)
    try:
        yield
    finally:
        upstream_speaker.WsManager = original


def find_probe(app):
    for speaker in app._speakers:
        manager = speaker._ws_manager
        probe = getattr(manager, "probe", None)
        if probe is not None and probe.current_connection():
            return probe
    return None


async def run(config_path, device, decoder, quiet_qobuz, mode, control):
    app = create_app(config_path, device, decoder, quiet_qobuz)
    print(f"EXPERIMENT: one WebSocket, dual roles ({mode}). "
          "Stop if renderer playback or selection changes.")
    print("Commands: state, queue, titles, refresh, quit."
          + (" Transport enabled; use only after confirming playback works." if control else " Read-only controller."))

    async def command(line):
        probe = find_probe(app)
        if probe is None:
            print("Waiting for renderer connection. Select the Loudness renderer in Qobuz.")
            return
        if line == "state":
            probe.show_status()
            return
        if not probe.joined.is_set() or probe.failed:
            print("No confirmed controller join.")
            return
        identity = app._api_client if app._auth_state["authenticated"] else None
        if identity is None:
            print("Sign in first.")
            return
        try:
            await probe.command(line, identity)
        except Exception as exc:
            print(f"Experimental command failed ({type(exc).__name__}).")

    with loudness_factory(app, device, decoder), install_dual_role(mode, control):
        renderer = asyncio.create_task(app.run())
        console = asyncio.create_task(read_commands(command))
        try:
            done, _ = await asyncio.wait((renderer, console), return_when=asyncio.FIRST_COMPLETED)
            if console in done and console.result():
                app._shutdown_event.set()
            await renderer
        finally:
            console.cancel()
            await asyncio.gather(console, return_exceptions=True)
            if not renderer.done():
                app._shutdown_event.set()
                await renderer
