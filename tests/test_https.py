"""Check PyAV HTTPS trust and diagnostic redaction on loopback only."""

import asyncio
import io
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from aiohttp import web
from aiohttp.test_utils import TestServer

from audio.decoder import DecoderError
from audio.pyav_decoder import decode


@unittest.skipUnless(shutil.which("openssl"), "Local TLS fixture requires openssl")
class HttpsTest(unittest.IsolatedAsyncioTestCase):
    async def test_https_trust_and_hostname(self):
        raw = bytes(range(256)) * 100
        audio = io.BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((2, 2, 44100, 0, "NONE", ""))
            wav.writeframes(raw)

        async def serve(request):
            return web.Response(body=audio.getvalue(), content_type="audio/wav")

        def read(url):
            return b"".join(data for _, data in decode(url, 0))

        with tempfile.TemporaryDirectory() as tmp:
            key, cert = Path(tmp, "key.pem"), Path(tmp, "cert.pem")
            await asyncio.to_thread(
                subprocess.run,
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=localhost",
                 "-addext", "subjectAltName=DNS:localhost"],
                check=True, capture_output=True,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            app = web.Application()
            app.router.add_get("/private.wav", serve)
            server = TestServer(app, host="127.0.0.1")
            await server.start_server(ssl=context)
            self.addAsyncCleanup(server.close)
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                url = f"https://localhost:{server.port}/private.wav?token=secret"
                self.assertEqual(await asyncio.to_thread(read, url), raw)
                with self.assertRaises(DecoderError) as caught:
                    await asyncio.to_thread(read, url.replace("localhost", "127.0.0.1"))
                message = str(caught.exception)
                self.assertIn("https open failed", message)
                self.assertIn("errno=", message)
                self.assertNotIn("secret", message)
                self.assertNotIn("private.wav", message)
