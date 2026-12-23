import unittest
from unittest.mock import AsyncMock, Mock

from qobuz_proxy.config import Config
from qobuz_proxy.connect.protocol import ProtocolCodec
from qobuz_proxy.proto import envelope, payload

from dual_role import dual_role_manager, install_dual_role
from qobuz_proxy import speaker
from qobuz_proxy.connect.ws_manager import WsManager
from test_controller import session, snapshot, report


def decode(codec, raw):
    size, offset = codec._decode_varint(raw, 1)
    outer = envelope.Payload.FromString(raw[offset:offset + size])
    return outer, payload.QConnectBatch.FromString(outer.payload)


class DualRoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_socket_both_modes_preserve_upstream_handlers_and_sequence(self):
        for mode in ("batch", "after"):
            with self.subTest(mode=mode):
                manager = dual_role_manager(mode)(Config())
                manager._ws = AsyncMock()
                manager._session_uuid = bytes(range(16))
                manager.register_handler(41, renderer := Mock())
                manager.register_handler(43, activation := Mock())
                manager.register_handler(90, upstream_queue := Mock())
                await manager._send_join_session()
                initial, batch = decode(manager._codec, manager._ws.send.call_args.args[0])
                self.assertEqual(len(batch.messages), 2 if mode == "batch" else 1)
                renderer_join = batch.messages[0].rndrSrvrJoinSession
                self.assertEqual(renderer_join.sessionUuid, manager._session_uuid)
                self.assertEqual(initial.src, manager._device_uuid)
                self.assertEqual(manager.probe.sent, mode == "batch")
                if mode == "batch":
                    self.assertEqual(batch.messages[1].ctrlSrvrJoinSession.deviceInfo,
                                     renderer_join.deviceInfo)
                manager._is_connected = True

                async def inbound(*messages):
                    incoming = ProtocolCodec(bytes(16))
                    frame = incoming.encode_payload(payload.QConnectBatch(messages=messages).SerializeToString())
                    await manager._handle_message(frame)

                active = payload.QConnectMessage(messageType=43)
                active.srvrRndrSetActive.active = True
                play = payload.QConnectMessage(messageType=41)
                play.srvrRndrSetState.playingState = 2
                await inbound(active, play)
                activation.assert_called_once()
                renderer.assert_called_once()
                self.assertTrue(manager.probe.sent)
                if mode == "after":
                    _, join = decode(manager._codec, manager._ws.send.call_args.args[0])
                    self.assertEqual(join.messages[0].ctrlSrvrJoinSession.deviceInfo,
                                     renderer_join.deviceInfo)
                reply = session()
                reply.srvrCtrlSessionState.sessionUuid = manager._session_uuid
                await inbound(reply, snapshot(), report(22))
                self.assertTrue(manager.probe.joined.is_set())
                self.assertEqual(manager.probe.current, 22)
                self.assertEqual(len(manager.probe.rows), 3)
                upstream_queue.assert_called_once()
                self.assertEqual(manager.probe.inbound[41], 1)
                sends = [decode(manager._codec, call.args[0])[0] for call in manager._ws.send.call_args_list]
                self.assertEqual([x.msgId for x in sends], sorted(set(x.msgId for x in sends)))
                self.assertTrue(all(x.src == manager._device_uuid for x in sends))
                self.assertIs(manager.probe.codec, manager._codec)
                self.assertFalse(manager.probe.control)
                # A refreshed socket must never receive a stale probe send.
                old = manager.probe
                manager._ws = AsyncMock()
                with self.assertRaises(RuntimeError):
                    await old.refresh()
                manager._ws.send.assert_not_awaited()

    async def test_rejected_join_does_not_remove_renderer_dispatch(self):
        manager = dual_role_manager("batch")(Config())
        manager._ws = AsyncMock()
        manager._session_uuid = bytes(range(16))
        await manager._send_join_session()
        manager._is_connected = True
        manager.register_handler(41, handler := Mock())
        error = payload.QConnectMessage(messageType=1)
        error.error.code = "10002"
        play = payload.QConnectMessage(messageType=41)
        play.srvrRndrSetState.playingState = 2
        frame = manager._codec.encode_payload(payload.QConnectBatch(messages=[error, play]).SerializeToString())
        await manager._handle_message(frame)
        self.assertTrue(manager.probe.failed)
        handler.assert_called_once()
        self.assertTrue(manager._is_connected)

    def test_factory_override_is_scoped(self):
        self.assertIs(speaker.WsManager, WsManager)
        with install_dual_role("after"):
            self.assertTrue(issubclass(speaker.WsManager, WsManager))
            self.assertIsNot(speaker.WsManager, WsManager)
        self.assertIs(speaker.WsManager, WsManager)
