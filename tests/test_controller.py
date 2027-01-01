import asyncio
import io
from pathlib import Path
import tempfile
import uuid
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from qobuz_proxy.proto import common, payload
from qobuz_proxy.auth import QobuzAPIClient
from qobuz_proxy.auth.oauth import OAUTH_APP_ID, OAUTH_APP_SECRET

from controller import Controller, ControllerJoinRejected, ControllerSessionMismatch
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
        self.c = Controller(bytes(16))
        self.c.send = AsyncMock()

    def sent(self):
        return [call.args[0] for call in self.c.send.call_args_list]

    async def test_session_must_match(self):
        requested = bytes(range(16))
        self.c.expected_session_uuid = requested
        for response in (session(), message(81)):
            with self.assertRaises(ControllerSessionMismatch):
                await self.c.handle(response)
            self.assertFalse(self.c.joined.is_set())
        self.assertEqual(self.sent(), [])
        response = session()
        response.srvrCtrlSessionState.sessionUuid = requested
        await self.c.handle(response)
        await self.c.handle(snapshot())
        self.assertTrue(self.c.joined.is_set())
        self.assertEqual(len(self.c.rows), 3)

    async def test_experimental_join_rejection_safe_diagnostics(self):
        error = message(1)
        error.error.code = "INVALID_REQUEST"
        error.error.message = "Missing deviceInfo for token TEST-SECRET"
        with self.assertLogs("loudness.controller", "ERROR") as captured:
            with self.assertRaises(ControllerJoinRejected):
                await self.c.handle(error)
        output = "\n".join(captured.output)
        self.assertIn("code=INVALID_REQUEST", output)
        self.assertIn("device info", output)
        self.assertIn("missing/required", output)
        self.assertNotIn("TEST-SECRET", output)
        self.assertFalse(self.c.joined.is_set())

    async def test_queue_snapshot_does_not_dump_tracks(self):
        with self.assertLogs("loudness.controller", "DEBUG") as captured:
            await self.c.handle(snapshot())
        self.assertTrue(any("Queue 4.2" in line for line in captured.output))
        self.assertNotIn("track 100", captured.output[0])
        await self.c.command("queue", None)
        self.assertIn("track 100", self.output.getvalue())

    async def test_transport_and_queue_invalidation(self):
        for msg in (session(), snapshot(), report(22)):
            await self.c.handle(msg)
        for cmd in ("pause", "play", "prev", "next"):
            await self.c.transport(Action(cmd))
        commands = [m.ctrlSrvrSetPlayerState for m in self.sent() if m.messageType == 62]
        self.assertEqual([m.playingState for m in commands], [3, 2, 2])
        self.assertFalse(commands[0].HasField("currentQueueItem"))
        self.assertEqual(commands[2].currentQueueItem.id, 11)
        self.assertEqual(commands[2].currentQueueItem.queueVersion.minor, 2)
        self.assertEqual(self.c.current, 22)
        await self.c.handle(message(95))
        await self.c.transport(Action.NEXT)
        self.assertEqual([m.messageType for m in self.sent()], [76, 77, 62, 62, 62, 76, 77])

    async def test_omitted_zero_position(self):
        await self.c.handle(session())
        q = snapshot()
        q.srvrCtrlQueueState.tracks[0].queueItemId = 0
        q.srvrCtrlQueueState.shuffleMode = False
        await self.c.handle(q)
        r = report(0)
        r.srvrCtrlRendererStateUpdated.state.ClearField("currentQueueIndex")
        await self.c.handle(r)
        self.assertEqual(self.c.current, 0)
        self.assertTrue((await self.c.transport(Action.NEXT)).accepted)
        self.assertEqual(self.sent()[-1].ctrlSrvrSetPlayerState.currentQueueItem.id, 22)
        self.assertFalse((await self.c.transport(Action.PREVIOUS)).accepted)
        r.srvrCtrlRendererStateUpdated.state.playingState = common.PLAYING_STATE_PAUSED
        await self.c.handle(r)
        self.assertEqual(self.c.current, 0)
        r.srvrCtrlRendererStateUpdated.state.playingState = 0
        await self.c.handle(r)
        self.assertIsNone(self.c.current)

    async def test_omitted_zero_requires_valid_queue(self):
        await self.c.handle(session())
        r = report(0)
        r.srvrCtrlRendererStateUpdated.state.ClearField("currentQueueIndex")
        await self.c.handle(r)
        self.assertIsNone(self.c.current)
        await self.c.handle(snapshot())
        await self.c.handle(r)
        self.assertIsNone(self.c.current)
        await self.c.handle(report(22))
        self.assertEqual(self.c.current, 22)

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
        await self.c.transport(Action.NEXT)
        q = snapshot()
        q.srvrCtrlQueueState.shuffledTrackIndexes.pop()
        await self.c.handle(q)
        await self.c.handle(report(11))
        await self.c.transport(Action.NEXT)
        self.assertEqual([m.messageType for m in self.sent()], [76, 77])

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
                api = QobuzAPIClient(OAUTH_APP_ID, OAUTH_APP_SECRET)
                self.assertTrue(await api.login_with_token("1", "old-test-token"))
                await self.c.handle(snapshot())
                await self.c.command("titles", api)
                self.assertEqual(self.c.names, {100: "Artist — Example"})
                self.assertIn("Resolved 1/2", self.output.getvalue())
                await self.c.command("titles", api)
        self.assertEqual(requests, [(t, "fresh-test-token") for t in ("100", "300", "300")])
        self.assertIn("Resolved 2/2", self.output.getvalue())
        self.assertNotIn("test-token", self.output.getvalue())
