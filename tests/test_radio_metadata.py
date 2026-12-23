"""Exercise the diagnostic against a local ICY stream; no station access required."""

import asyncio
import shutil
import subprocess
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from experiments.radio_metadata import check_icy, watch_pyav


@unittest.skipUnless(shutil.which("ffmpeg"), "Local ICY fixture requires ffmpeg")
class RadioMetadataTest(unittest.IsolatedAsyncioTestCase):
    async def test_icy_metadata(self):
        audio = await asyncio.to_thread(subprocess.check_output, [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "12", "-b:a", "128k", "-f", "mp3", "pipe:1",
        ])
        interval = 4096
        received = []

        async def serve(request):
            received.append(request.headers.get("Icy-MetaData"))
            payload = bytearray()
            for i in range(0, len(audio) - interval, interval):
                title = "First track" if i < interval * 24 else "Second track"
                metadata = f"StreamTitle='{title}';".encode()
                padded = metadata + b"\0" * (-len(metadata) % 16)
                payload.extend(audio[i:i + interval])
                payload.append(len(padded) // 16)
                payload.extend(padded)
            return web.Response(body=payload, headers={
                "Content-Type": "audio/mpeg",
                "icy-name": "Fixture Radio",
                "icy-metaint": str(interval),
            })

        app = web.Application()
        app.router.add_get("/radio", serve)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        url = str(server.make_url("/radio"))

        pyav_output = []
        await asyncio.to_thread(watch_pyav, url, 3, pyav_output.append)
        self.assertIn("Fixture Radio", "\n".join(pyav_output))
        self.assertIn("First track", "\n".join(pyav_output))

        raw_output = []
        await asyncio.to_thread(check_icy, url, 3, raw_output.append)
        self.assertIn("First track", "\n".join(raw_output))
        self.assertEqual(received, ["1", "1"])
