"""Pinned upstream adapter: register both Qobuz roles on one WebSocket (ADR-006)."""

from contextlib import contextmanager
import logging

from qobuz_proxy import speaker as upstream_speaker
from qobuz_proxy.connect.protocol import MessageType
from qobuz_proxy.proto import envelope, payload
from qobuz_proxy.connect.ws_manager import WsManager

from controller import Controller
from control_model import CommandResult

log = logging.getLogger("loudness.connect")
CONTROLLER_TYPES = frozenset((1, 81, 82, 83, 85, 86, 88, 89, 90, 91, 92,
                              93, 94, 95, 96, 102, 103, 104, 105))


def append_controller_join(codec, frame):
    """Preserve upstream's exact renderer DeviceInfo, envelope and batch IDs."""
    size, offset = codec._decode_varint(frame, 1)
    outer = envelope.Payload.FromString(frame[offset:offset + size])
    batch = payload.QConnectBatch.FromString(outer.payload)
    renderer = next(msg.rndrSrvrJoinSession for msg in batch.messages
                    if msg.HasField("rndrSrvrJoinSession"))
    msg = batch.messages.add(messageType=61)
    msg.ctrlSrvrJoinSession.deviceInfo.CopyFrom(renderer.deviceInfo)
    # No explicit controller sessionUuid: use the already subscribed channel.
    outer.payload = batch.SerializeToString()
    return codec._pack_frame(MessageType.PAYLOAD, outer.SerializeToString())


class SharedSocketController(Controller):
    """A per-connection mirror. Upstream alone owns the socket and receive loop."""

    def __init__(self, manager):
        super().__init__(manager._session_uuid)
        self.manager = manager
        self.codec = manager._codec
        self.socket = manager._ws
        self.failed = False

    def current_connection(self):
        return (self.manager.controller is self and self.manager._ws is self.socket
                and self.socket is not None and not self.manager._external_playback
                and self.manager._session_uuid == self.expected_session_uuid
                and self.manager.is_connected)

    def available(self):
        return self.current_connection() and not self.failed and self.joined.is_set()

    @property
    def transport_available(self):
        return self.available() and self.manager.is_renderer_active and self.active is not None

    async def send(self, message):
        generation = self.manager._ownership_generation
        renderer = self.active

        def allowed():
            if not self.current_connection() or self.failed:
                return False
            if message.messageType == 62:
                return (self.available() and self.manager.is_renderer_active
                        and self.manager._ownership_generation == generation
                        and self.active == renderer and renderer is not None)
            return True

        def encode():
            batch = payload.QConnectBatch(messagesTime=self.codec._now_ms(),
                                          messagesId=self.codec._next_batch_id())
            batch.messages.append(message)
            return self.codec.encode_payload(batch.SerializeToString())

        if not await self.manager._encode_and_send(encode, allowed=allowed):
            raise RuntimeError("Shared Qobuz connection or renderer no longer available")

    async def transport(self, action, position_ms=None):
        if not self.transport_available:
            return CommandResult(False, "Select Loudness in the Qobuz app first.")
        return await super().transport(action, position_ms)


class DualRoleManager(WsManager):
    controller = None

    async def _send_join_session(self):
        self.controller = SharedSocketController(self)
        original = self._codec.encode_join_session
        previous_override = self._codec.__dict__.get("encode_join_session")

        def encode(*args, **kwargs):
            return append_controller_join(self._codec, original(*args, **kwargs))

        self._codec.encode_join_session = encode
        try:
            await super()._send_join_session()
        finally:
            if previous_override is None:
                del self._codec.encode_join_session
            else:
                self._codec.encode_join_session = previous_override

    async def _handle_payload(self, decoded):
        # Preserve all upstream renderer dispatch, including renderer queue messages.
        await super()._handle_payload(decoded)
        controller = self.controller
        if (controller is None or not controller.current_connection()
                or controller.failed or not decoded.payload):
            return
        batch = self._codec.decode_qconnect_batch(decoded.payload)
        if not batch:
            return
        try:
            for msg in batch.messages:
                if not controller.current_connection():
                    return
                if msg.messageType in CONTROLLER_TYPES and (
                        msg.messageType in (1, 81, 83) or controller.joined.is_set()):
                    await controller.handle(msg)
        except Exception as exc:
            controller.failed = True
            log.warning("Qobuz controller unavailable (%s); renderer remains enabled.",
                        type(exc).__name__)


@contextmanager
def install_dual_role():
    original = upstream_speaker.WsManager
    if original is not WsManager:
        raise RuntimeError("Unexpected upstream WebSocket manager")
    upstream_speaker.WsManager = DualRoleManager
    try:
        yield
    finally:
        upstream_speaker.WsManager = original


class ControllerService:
    """Facade for the player: resolve the current authenticated session on demand."""

    def __init__(self, app):
        self.app = app

    def identity(self):
        api = self.app._api_client if self.app._auth_state["authenticated"] else None
        return api if api and api.user_auth_token else None

    def get_controller(self):
        if self.identity() is None:
            return None
        for speaker in self.app._speakers:
            controller = getattr(speaker._ws_manager, "controller", None)
            if controller is not None and controller.available():
                return controller
        return None

    async def transport(self, action, position_ms=None):
        controller = self.get_controller()
        if controller is None:
            return CommandResult(False, "Controller unavailable. Select Loudness in the Qobuz app first.")
        try:
            return await controller.transport(action, position_ms)
        except Exception as exc:
            log.warning("Controller transport failed (%s)", type(exc).__name__)
            return CommandResult(False, f"Controller command failed ({type(exc).__name__}).")

    async def command(self, line):
        controller = self.get_controller()
        if line == "session-check":
            if controller is None:
                print("Session comparison: unavailable — select Loudness in the Qobuz app.")
            else:
                print("Session comparison: MATCH · shared WebSocket · renderer active:",
                      controller.manager.is_renderer_active)
            return
        if controller is None:
            print("Controller unavailable. Playback can still be controlled from the Qobuz app.")
            return
        try:
            await controller.command(line, self.identity())
        except Exception as exc:
            log.warning("Controller command failed (%s)", type(exc).__name__)
            print(f"Controller command failed ({type(exc).__name__}). Try again when connected.")
