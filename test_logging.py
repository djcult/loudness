import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class QuietLoggingTest(unittest.TestCase):
    def test_quiet_filter_only_hides_upstream_low_priority(self):
        code = """
import logging
import sys
from qobuz import configure_logging
configure_logging('debug', sys.argv[1] == 'quiet')
for name in ('qobuz_proxy', 'qobuz_proxy.playback.player', 'loudness', 'audio.player'):
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    for level in ('debug', 'info', 'warning', 'error'):
        getattr(logger, level)(f'marker:{name}:{level}')
"""
        for mode in ("normal", "quiet"):
            output = subprocess.check_output([sys.executable, "-c", code, mode], text=True)
            for name in ("qobuz_proxy", "qobuz_proxy.playback.player", "loudness", "audio.player"):
                for level in ("debug", "info", "warning", "error"):
                    hidden = mode == "quiet" and name.startswith("qobuz_proxy") and level in ("debug", "info")
                    self.assertEqual(f"marker:{name}:{level}" in output, not hidden)

    def test_launchers_forward_flags_and_preserve_device_shorthand(self):
        root = Path(__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            for name in ("mvp.sh", "alsa.example.yaml", "radio.example.yaml", "dsp.example.yaml", "streamdeck.example.yaml"):
                shutil.copy(root / name, path / name)
            fake_uv = path / "uv"
            fake_uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            fake_uv.chmod(0o755)
            env = dict(os.environ, PATH=f"{path}:{os.environ['PATH']}")
            for script in ("mvp.sh",):
                for args in (["--quiet-qobuz"], ["hw:USB,0", "--quiet-qobuz"],
                             ["--quiet-qobuz", "--device", "hw:USB,0"],
                             ["--quiet-qobuz", "--streamdeck"]):
                    output = subprocess.check_output(["sh", str(path / script), *args],
                                                     env=env, text=True).splitlines()
                    self.assertIn("--quiet-qobuz", output)
                    if "--streamdeck" in args:
                        self.assertEqual(output[output.index("--extra") + 1], "streamdeck")
                        self.assertTrue((path / ".probe/streamdeck.yaml").is_file())
                        self.assertEqual(output[output.index("--streamdeck-config") + 1],
                                         str(path / ".probe/streamdeck.yaml"))
                    else:
                        self.assertNotIn("--extra", output)
                    if "hw:USB,0" in args:
                        self.assertEqual(output[output.index("--device") + 1], "hw:USB,0")
                    else:
                        self.assertNotIn("--device", output)
