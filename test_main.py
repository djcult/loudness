import asyncio
import io
from contextlib import redirect_stdout
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import websockets
from qobuz_proxy.auth.tokens import WSToken
from qobuz_proxy.connect.protocol import ProtocolCodec
from qobuz_proxy.proto import envelope, payload

from main import ControllerService, controller_client, orchestrate
from test_controller import session, snapshot, report


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(.005)
    await asyncio.wait_for(wait(), 3)


def identity():
    return SimpleNamespace(app_id="test-app", app_secret="test-secret",
                           user_id="1", user_auth_token="test-user")


class IntegratedTest(unittest.IsolatedAsyncioTestCase):
    def test_independent_api_client(self):
        source = identity()
        source._has_ws_token = True
        source.x_session_id = "renderer-session"
        api = controller_client(source)
        self.assertEqual(api.user_auth_token, source.user_auth_token)
        self.assertEqual(api.user_id, source.user_id)
        self.assertFalse(api._has_ws_token)
        self.assertIsNone(api.x_session_id)

    async def test_reconnect_and_logout(self):
        sessions = []
        requests = []
        codec = ProtocolCodec(bytes(16))

        async def server(ws):
            sessions.append(ws)
            try:
                for _ in range(3):
                    requests.append(await ws.recv())
                batch = payload.QConnectBatch(messages=[session(), snapshot(), report(22)])
                await ws.send(codec.encode_payload(batch.SerializeToString()))
                async for frame in ws:
                    requests.append(frame)
            except websockets.ConnectionClosed:
                pass

        app = SimpleNamespace(_auth_state={"authenticated": False}, _api_client=None)
        service = ControllerService(app, bytes(range(16)), retry_seconds=.02, poll_seconds=.005,
                                    device_name="Office Controller")
        async with websockets.serve(server, "127.0.0.1", 0) as listener:
            endpoint = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"

            async def mint():
                return WSToken("mock-jwt", int(time.time()) + 3600, endpoint)

            with patch("main.QobuzAPIClient.get_ws_token", side_effect=mint) as mint_ws:
                task = asyncio.create_task(service.run())
                try:
                    await service.command("pause")
                    self.assertEqual(len(sessions), 0)
                    app._api_client = identity()
                    app._auth_state["authenticated"] = True
                    await until(lambda: service.connection and service.connection[1].current == 22)
                    first = service.connection[1]
                    self.assertEqual(first.codec.device_uuid, bytes(range(16)))
                    first_join = codec.decode_qconnect_batch(codec.decode_frame(requests[2]).payload).messages[0]
                    self.assertEqual(first_join.ctrlSrvrJoinSession.deviceInfo.friendlyName, "Office Controller")
                    await service.command("next")
                    await until(lambda: any(
                        f[0] == 6 and codec.decode_qconnect_batch(codec.decode_frame(f).payload)
                        .messages[0].messageType == 62 for f in requests))
                    await service.command("reconnect")
                    await until(lambda: service.connection and service.connection[1] is not first)
                    self.assertEqual(service.connection[1].codec.device_uuid, first.codec.device_uuid)
                    self.assertEqual(mint_ws.await_count, 2)
                    app._auth_state["authenticated"] = False
                    await until(lambda: service.connection is None)
                    await asyncio.sleep(.05)
                    self.assertEqual(mint_ws.await_count, 2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_hidden_controller_waits_for_active_session_and_rejoins(self):
        codec = ProtocolCodec(bytes(16))
        joins = []
        sockets = []
        first_uuid = bytes(range(16))
        second_uuid = bytes(reversed(range(16)))

        async def server(ws):
            sockets.append(ws)
            try:
                await ws.recv()  # authenticate
                sub_frame = await ws.recv()
                size, offset = codec._decode_varint(sub_frame, 1)
                subscribed = envelope.Subscribe.FromString(sub_frame[offset:offset + size])
                frame = codec.decode_frame(await ws.recv())
                join = payload.QConnectBatch.FromString(frame.payload).messages[0].ctrlSrvrJoinSession
                joins.append((join.sessionUuid, join.HasField("deviceInfo"), tuple(subscribed.channels)))
                reply = session()
                reply.srvrCtrlSessionState.sessionUuid = join.sessionUuid
                batch = payload.QConnectBatch(messages=[reply, snapshot(), report(22)])
                await ws.send(codec.encode_payload(batch.SerializeToString()))
                async for _ in ws:
                    pass
            except websockets.ConnectionClosed:
                pass

        handler = SimpleNamespace(_active=False)
        manager = SimpleNamespace(_session_uuid=first_uuid)
        speaker = SimpleNamespace(_playback_handler=handler, _ws_manager=manager)
        app = SimpleNamespace(_auth_state={"authenticated": True}, _api_client=identity(),
                              _speakers=[speaker])
        service = ControllerService(app, bytes(16), retry_seconds=.02, poll_seconds=.005, hidden=True)
        async with websockets.serve(server, "127.0.0.1", 0) as listener:
            endpoint = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"

            async def mint():
                return WSToken("mock-jwt", int(time.time()) + 3600, endpoint)

            with patch("main.QobuzAPIClient.get_ws_token", side_effect=mint) as mint_ws:
                task = asyncio.create_task(service.run())
                try:
                    await asyncio.sleep(.03)
                    self.assertEqual(mint_ws.await_count, 0)
                    handler._active = True
                    await until(lambda: service.get_controller() is not None and service.get_controller().current == 22)
                    first = service.get_controller()
                    self.assertEqual(joins, [(first_uuid, False, (first_uuid,))])
                    manager._session_uuid = second_uuid
                    self.assertIsNone(service.get_controller())  # stale result is immediately hidden
                    await until(lambda: service.get_controller() is not None and service.get_controller() is not first)
                    self.assertEqual(joins, [(first_uuid, False, (first_uuid,)), (second_uuid, False, (second_uuid,))])
                    handler._active = False
                    self.assertIsNone(service.get_controller())
                    await until(lambda: service.connection is None)
                    await asyncio.sleep(.03)
                    self.assertEqual(mint_ws.await_count, 2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_session_check_compares_without_showing_ids(self):
        requested = bytes(range(16))
        handler = SimpleNamespace(_active=True)
        manager = SimpleNamespace(_session_uuid=requested)
        speaker = SimpleNamespace(_playback_handler=handler, _ws_manager=manager)
        app = SimpleNamespace(_auth_state={"authenticated": True}, _api_client=identity(),
                              _speakers=[speaker])
        service = ControllerService(app, bytes(16))
        reply = session().srvrCtrlSessionState
        service.connection = (app._api_client, SimpleNamespace(session=reply), None)
        for value, expected in ((requested, "MATCH"), (bytes(16), "DIFFERENT")):
            reply.sessionUuid = value
            with redirect_stdout(io.StringIO()) as output:
                await service.command("session-check")
            self.assertIn("Session comparison: " + expected, output.getvalue())
            self.assertNotIn(requested.hex(), output.getvalue())
        handler._active = False
        with redirect_stdout(io.StringIO()) as output:
            await service.command("session-check")
        self.assertIn("Session comparison: unavailable", output.getvalue())
        handler._active = True
        reply.ClearField("sessionUuid")
        with redirect_stdout(io.StringIO()) as output:
            await service.command("session-check")
        self.assertIn("Controller session UUID: unavailable", output.getvalue())
        service.connection = None
        with redirect_stdout(io.StringIO()) as output:
            await service.command("session-check")
        self.assertIn("Session comparison: unavailable", output.getvalue())

    async def test_quit_shuts_down_renderer_and_controller(self):
        stopped = asyncio.Event()
        controller_stopped = asyncio.Event()
        shutdown = asyncio.Event()

        async def renderer():
            await shutdown.wait()
            stopped.set()

        async def worker():
            try:
                await asyncio.Future()
            finally:
                controller_stopped.set()

        app = SimpleNamespace(run=renderer, _shutdown_event=shutdown)
        service = SimpleNamespace(run=worker, command=AsyncMock())
        with patch("main.read_commands", AsyncMock(return_value=True)):
            await asyncio.wait_for(orchestrate(app, service), 2)
        self.assertTrue(stopped.is_set())
        self.assertTrue(controller_stopped.is_set())

    async def test_console_eof_leaves_renderer_running(self):
        shutdown = asyncio.Event()
        service = Mock(run=AsyncMock(side_effect=shutdown.wait))
        app = SimpleNamespace(run=shutdown.wait, _shutdown_event=shutdown)
        with patch("main.read_commands", AsyncMock(return_value=False)):
            task = asyncio.create_task(orchestrate(app, service))
            await asyncio.sleep(.02)
            self.assertFalse(task.done())
            shutdown.set()
            await asyncio.wait_for(task, 2)
