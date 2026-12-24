import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from qobuz_proxy.config import Config
from qobuz_proxy.connect.protocol import ProtocolCodec
from qobuz_proxy.proto import envelope, payload
from qobuz_proxy import speaker
from qobuz_proxy.connect.ws_manager import WsManager

from dual_role import DualRoleManager, ControllerService, install_dual_role
from tests.test_controller import session, snapshot, report
from control_model import Action
from player_control import PlayerController, QobuzMediaSource
from sources import SourceManager
from console import Console


def decode(codec, raw):
    size, offset = codec._decode_varint(raw, 1)
    outer = envelope.Payload.FromString(raw[offset:offset + size])
    return outer, payload.QConnectBatch.FromString(outer.payload)


class DualRoleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = DualRoleManager(Config())
        self.manager._session_uuid = bytes(range(16))
        self.app = SimpleNamespace(_auth_state={"authenticated": True},
                                   _api_client=SimpleNamespace(user_auth_token="fake"),
                                   _speakers=[SimpleNamespace(_ws_manager=self.manager)])
        self.service = ControllerService(self.app)
        await self.join()

    async def join(self):
        self.manager._ws = AsyncMock()
        await self.manager._send_join_session()
        self.manager._is_connected = True

    async def inbound(self, *messages):
        incoming = ProtocolCodec(bytes(16))
        frame = incoming.encode_payload(payload.QConnectBatch(messages=messages).SerializeToString())
        await self.manager._handle_message(frame)

    async def activate(self):
        active = payload.QConnectMessage(messageType=43)
        active.srvrRndrSetActive.active = True
        reply = session()
        reply.srvrCtrlSessionState.sessionUuid = self.manager._session_uuid
        await self.inbound(active, reply, snapshot(), report(22))

    async def test_batch_preserves_handlers_and_sequence(self):
        m = self.manager
        initial, batch = decode(m._codec, m._ws.send.call_args.args[0])
        self.assertEqual([x.messageType for x in batch.messages], [21, 61])
        renderer = batch.messages[0].rndrSrvrJoinSession
        self.assertEqual(renderer.sessionUuid, m._session_uuid)
        self.assertEqual(initial.src, m._device_uuid)
        self.assertEqual(batch.messages[1].ctrlSrvrJoinSession.deviceInfo, renderer.deviceInfo)
        m.register_handler(41, handler := Mock())
        m.register_handler(90, queue := Mock())
        await self.activate()
        play = payload.QConnectMessage(messageType=41)
        play.srvrRndrSetState.playingState = 2
        await self.inbound(play)
        handler.assert_called_once()
        queue.assert_called_once()
        self.assertIs(self.service.get_controller(), m.controller)
        self.assertEqual(m.controller.current, 22)
        self.assertEqual(len(m.controller.rows), 3)
        self.assertTrue((await self.service.transport(Action.NEXT)).accepted)
        sends = [decode(m._codec, call.args[0])[0] for call in m._ws.send.call_args_list]
        self.assertEqual([x.msgId for x in sends], sorted(set(x.msgId for x in sends)))
        self.assertTrue(all(x.src == m._device_uuid for x in sends))

    async def test_reconnect_and_logout_invalidate_old_mirror(self):
        await self.activate()
        old = self.service.get_controller()
        self.manager._invalidate_connection()
        self.assertIsNone(self.service.get_controller())
        self.assertFalse((await self.service.transport(Action.PAUSE)).accepted)
        await self.join()
        self.assertIsNone(self.service.get_controller())
        with self.assertRaises(RuntimeError):
            await old.refresh()
        self.assertEqual(self.manager._ws.send.await_count, 1)
        await self.activate()
        self.assertIsNot(self.service.get_controller(), old)
        self.app._auth_state["authenticated"] = False
        self.assertIsNone(self.service.get_controller())

    async def test_deactivation_blocks_transport_waiting_for_send_lock(self):
        await self.activate()
        m = self.manager
        async with m._send_lock:
            request = asyncio.create_task(self.service.transport(Action.PAUSE))
            await asyncio.sleep(0)
            m._renderer_active = False
            m._ownership_generation += 1
        self.assertFalse((await request).accepted)
        self.assertFalse((await self.service.transport(Action.PAUSE)).accepted)

    async def test_rejected_join_preserves_renderer_dispatch(self):
        m = self.manager
        m.register_handler(41, handler := Mock())
        error = payload.QConnectMessage(messageType=1)
        error.error.code = "10002"
        play = payload.QConnectMessage(messageType=41)
        play.srvrRndrSetState.playingState = 2
        await self.inbound(error, play)
        self.assertTrue(m.controller.failed)
        handler.assert_called_once()
        self.assertTrue(m.is_connected)
        self.assertIsNone(self.service.get_controller())

    async def test_console_player_control_sends_on_same_socket(self):
        await self.activate()
        m = self.manager
        sources = SourceManager(Mock(), {}, AsyncMock(),
                                lambda: object() if m.is_renderer_active else None)
        player = PlayerController(sources, QobuzMediaSource(sources, self.service, lambda: None))
        console = Console(player)
        self.assertTrue(player.get_state().active.transport_available)
        for cmd in ("pause", "play", "next", "seek 2500"):
            await console.command(cmd)
        messages = [decode(m._codec, call.args[0])[1].messages[0]
                    for call in m._ws.send.call_args_list]
        commands = [x.ctrlSrvrSetPlayerState for x in messages if x.messageType == 62]
        self.assertEqual(len(commands), 4)
        self.assertEqual(commands[0].playingState, 3)
        self.assertEqual(commands[1].playingState, 2)
        self.assertEqual(commands[2].currentQueueItem.id, 11)
        self.assertEqual(commands[3].currentPosition, 2500)
        await sources.shutdown()

    def test_factory_override_is_scoped(self):
        self.assertIs(speaker.WsManager, WsManager)
        with install_dual_role():
            self.assertIs(speaker.WsManager, DualRoleManager)
        self.assertIs(speaker.WsManager, WsManager)
