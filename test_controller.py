import asyncio
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock

import websockets
from qobuz_proxy.connect.protocol import ProtocolCodec
from qobuz_proxy.proto import common, payload

from controller import Controller, frames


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
