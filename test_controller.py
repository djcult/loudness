import asyncio
import io
from pathlib import Path
import tempfile
import uuid
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, patch

import websockets
from aiohttp import web
from aiohttp.test_utils import TestServer
from qobuz_proxy.connect.protocol import ProtocolCodec
from qobuz_proxy.proto import common, envelope, payload

from controller import Controller, ControllerJoinRejected, ControllerSessionMismatch, QobuzAPIClient, frames, signed_in_client, load_controller_name, renderer_device_info
from control_model import Action


def message(kind):
    return payload.QConnectMessage(messageType=kind)


def snapshot():
    msg = message(90)
    queue = msg.srvrCtrlQueueState
    queue.queueVersion.major = 4
    queue.queueVersion.minor = 2
    for item, track in [(11, 100), (22, 100), (33, 300)]:
        queue.tracks.add(queueItemId=item, trackId=track)
    queue.shuffleMode = True
    queue.shuffledTrackIndexes.extend([1, 0, 2])
    return msg


def report(item):
    msg = message(82)
    state = msg.srvrCtrlRendererStateUpdated
    state.rendererId = 7
    state.state.currentQueueIndex = item
    state.state.playingState = common.PLAYING_STATE_PLAYING
    return msg


def session():
    msg = message(81)
    msg.srvrCtrlSessionState.sessionId = 7
    msg.srvrCtrlSessionState.sessionUuid = bytes(16)
    return msg


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.c = Controller(AsyncMock(), control=True)

    def sent(self):
        return [payload.QConnectBatch.FromString(self.c.codec.decode_frame(call.args[0]).payload)
                .messages[0] for call in self.c.ws.send.call_args_list if call.args[0][0] == 6]

    async def test_read_only_loopback(self):
        received = []
        codec = ProtocolCodec(bytes(16))

        def packet(msg):
            batch = payload.QConnectBatch(messages=[msg])
            return codec.encode_payload(batch.SerializeToString())

        async def server(ws):
            for _ in range(3):
                received.append(await ws.recv())
            await ws.send(packet(session()) + packet(snapshot()) + packet(report(22)))
            for _ in range(2):
                received.append(await ws.recv())

        async with websockets.serve(server, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                probe = Controller(ws)
                await probe.join("mock-secret")
                await asyncio.wait_for(probe.receive(), 3)
                for command in ("play", "pause", "next", "prev"):
                    await probe.command(command, None)
        self.assertEqual([f[0] for f in received], [1, 2, 6, 6, 6])
        messages = [payload.QConnectBatch.FromString(codec.decode_frame(f).payload).messages[0]
                    for f in received[2:]]
        self.assertEqual([m.messageType for m in messages], [61, 76, 77])
        self.assertFalse(messages[0].ctrlSrvrJoinSession.HasField("deviceInfo"))
        self.assertEqual(probe.current, 22)
        self.assertEqual(probe.rows, [(22, 100), (11, 100), (33, 300)])
        self.assertNotIn("mock-secret", self.output.getvalue())

    async def test_hidden_join_is_explicit_and_has_no_device_info(self):
        requested = bytes(range(16))
        await self.c.join("fake", session_uuid=requested)
        join = self.sent()[0].ctrlSrvrJoinSession
        sub_frame = self.c.ws.send.call_args_list[1].args[0]
        self.assertEqual(sub_frame[0], 2)
        size, offset = self.c.codec._decode_varint(sub_frame, 1)
        sub = envelope.Subscribe.FromString(sub_frame[offset:offset + size])
        self.assertEqual(list(sub.channels), [requested])
        self.assertEqual(join.sessionUuid, requested)
        self.assertFalse(join.HasField("deviceInfo"))
        for response in (session(), message(81)):
            with self.assertRaises(ControllerSessionMismatch):
                await self.c.handle(response)
            self.assertFalse(self.c.joined.is_set())
        self.assertEqual(len(self.sent()), 1)  # no refresh of a different session
        response = session()
        response.srvrCtrlSessionState.sessionUuid = requested
        await self.c.handle(response)
        self.assertTrue(self.c.joined.is_set())
        await self.c.handle(snapshot())
        self.assertEqual(len(self.c.rows), 3)
        with self.assertRaises(ValueError):
            await self.c.join("fake", device=True, session_uuid=requested)
        with self.assertRaises(ValueError):
            await self.c.join("fake", session_uuid=b"invalid")

    async def test_minimal_join_omits_device_type_and_capabilities(self):
        await self.c.join("fake", device=True, minimal_device=True)
        join = self.sent()[0].ctrlSrvrJoinSession
        self.assertFalse(join.HasField("sessionUuid"))
        self.assertEqual(join.deviceInfo.deviceUuid, self.c.codec.device_uuid)
        self.assertEqual(join.deviceInfo.friendlyName, "Loudness Controller")
        for field in ("type", "brand", "model", "capabilities"):
            self.assertFalse(join.deviceInfo.HasField(field))
        sub_frame = self.c.ws.send.call_args_list[1].args[0]
        size, offset = self.c.codec._decode_varint(sub_frame, 1)
        sub = envelope.Subscribe.FromString(sub_frame[offset:offset + size])
        self.assertEqual(list(sub.channels), [])
        for msg in (session(), snapshot(), report(22)):
            await self.c.handle(msg)
        self.assertTrue(self.c.joined.is_set())
        self.assertTrue((await self.c.transport(Action.NEXT)).accepted)

    async def test_experimental_join_rejection_safe_diagnostics(self):
        await self.c.join("fake", session_uuid=bytes(16))
        error = message(1)
        error.error.code = "INVALID_REQUEST"
        error.error.message = "Missing deviceInfo for token TEST-SECRET"
        with self.assertRaises(ControllerJoinRejected):
            await self.c.handle(error)
        self.assertIn("code=INVALID_REQUEST", self.output.getvalue())
        self.assertIn("device info", self.output.getvalue())
        self.assertIn("missing/required", self.output.getvalue())
        self.assertNotIn("TEST-SECRET", self.output.getvalue())
        self.assertFalse(self.c.joined.is_set())

    async def test_configured_controller_name_changes_no_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "controller.yaml"
            self.assertEqual(load_controller_name(path), "Loudness Controller")
            path.write_text("name: Office Control\n")
            name = load_controller_name(path)
            device_id = self.c.codec.device_uuid
            self.c.device_name = name
            await self.c.join("fake", device=True)
            info = self.sent()[0].ctrlSrvrJoinSession.deviceInfo
            self.assertEqual(info.friendlyName, "Office Control")
            self.assertEqual(info.deviceUuid, device_id)
            path.write_text("name: ''")
            with self.assertRaises(ValueError):
                load_controller_name(path)

    async def test_shared_renderer_identity_join_uses_matching_info_and_src(self):
        uid = "00000000-0000-4000-8000-000000000003"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "alsa.yaml"
            path.write_text(f"speakers:\n  - name: LOUDNESS\n    uuid: {uid}\n"
                            "    backend: local\n    device_type: streamer\n    max_quality: 27\n")
            info = renderer_device_info(path)
            self.assertEqual(info.friendlyName, "LOUDNESS")
            self.assertEqual(info.deviceUuid, uuid.UUID(uid).bytes)
            self.assertEqual(info.type, common.DEVICE_TYPE_SPEAKERBOX)
            self.assertEqual(info.capabilities.volumeRemoteControl, 1)
            shared = Controller(AsyncMock(), device_uuid=info.deviceUuid)
            await shared.join("fake", device=True, shared_info=info)
            frame = shared.ws.send.call_args.args[0]
            size, offset = shared.codec._decode_varint(frame, 1)
            outer = envelope.Payload.FromString(frame[offset:offset+size])
            self.assertEqual(outer.src, info.deviceUuid)
            join = payload.QConnectBatch.FromString(outer.payload).messages[0].ctrlSrvrJoinSession
            self.assertEqual(join.deviceInfo, info)
            self.assertFalse(join.HasField("sessionUuid"))
            self.assertFalse(shared.control)
            with self.assertRaises(ValueError):
                await self.c.join("fake", device=True, shared_info=info)

    async def test_transport_and_queue_invalidation(self):
        await self.c.join("fake", device=True)
        self.assertTrue(self.sent()[0].ctrlSrvrJoinSession.HasField("deviceInfo"))
        for msg in (session(), snapshot(), report(22)):
            await self.c.handle(msg)
        for cmd in ("pause", "play", "prev", "next"):
            await self.c.command(cmd, None)
        commands = [m.ctrlSrvrSetPlayerState for m in self.sent() if m.messageType == 62]
        self.assertEqual([m.playingState for m in commands], [3, 2, 2])
        self.assertFalse(commands[0].HasField("currentQueueItem"))
        self.assertEqual(commands[2].currentQueueItem.id, 11)
        self.assertEqual(commands[2].currentQueueItem.queueVersion.minor, 2)
        self.assertEqual(self.c.current, 22)
        await self.c.handle(message(95))
        await self.c.command("next", None)
        self.assertEqual([m.messageType for m in self.sent()], [61, 76, 77, 62, 62, 62, 76, 77])

    async def test_seek_preserves_play_pause_state(self):
        for msg in (session(), snapshot(), report(22)):
            await self.c.handle(msg)
        result = await self.c.transport(Action.SEEK, 2500)
        self.assertTrue(result.accepted)
        request = self.sent()[-1].ctrlSrvrSetPlayerState
        self.assertEqual(request.currentPosition, 2500)
        self.assertFalse(request.HasField("playingState"))
        self.assertFalse(request.HasField("currentQueueItem"))
        self.assertFalse((await self.c.transport(Action.SEEK, -1)).accepted)

    async def test_unknown_position_or_bad_shuffle(self):
        for msg in (session(), snapshot(), report(1)):
            await self.c.handle(msg)
        await self.c.command("next", None)
        q = snapshot()
        q.srvrCtrlQueueState.shuffledTrackIndexes.pop()
        await self.c.handle(q)
        await self.c.handle(report(11))
        await self.c.command("next", None)
        self.assertEqual([m.messageType for m in self.sent()], [76, 77])
        with self.assertRaises(ValueError):
            list(frames(self.c.codec, bytes([6, 90])))

    async def test_titles_use_login_token_and_retry_only_missing_tracks(self):
        requests = []

        async def login(request):
            return web.json_response({"user_auth_token": "fresh-test-token"})

        async def metadata(request):
            track = request.query["track_id"]
            requests.append((track, request.headers.get("X-User-Auth-Token")))
            if track == "300" and len(requests) == 2:
                return web.json_response({"title": ""})
            return web.json_response({"title": "Example", "performer": {"name": "Artist"}})

        app = web.Application()
        app.router.add_post("/user/login", login)
        app.router.add_get("/track/get", metadata)
        async with TestServer(app) as server:
            with patch.object(QobuzAPIClient, "API_BASE", str(server.make_url("/")).rstrip("/")):
                api = await signed_in_client({"user_id": "1", "user_auth_token": "old-test-token"})
                await self.c.handle(snapshot())
                await self.c.command("titles", api)
                self.assertEqual(self.c.names, {100: "Artist — Example"})
                self.assertIn("Resolved 1/2", self.output.getvalue())
                await self.c.command("titles", api)
        self.assertEqual(requests, [(t, "fresh-test-token") for t in ("100", "300", "300")])
        self.assertIn("Resolved 2/2", self.output.getvalue())
        self.assertNotIn("test-token", self.output.getvalue())
