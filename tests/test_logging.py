import logging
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
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            shutil.copy(root / "mvp.sh", path / "mvp.sh")
            shutil.copytree(root / "config.example", path / "config.example")
            fake_uv = path / "uv"
            fake_uv.write_text('#!/bin/sh\nprintf "STATE=%s\\n" "$QOBUZPROXY_DATA_DIR"\nprintf "%s\\n" "$@"\n')
            fake_uv.chmod(0o755)
            env = dict(os.environ, PATH=f"{path}:{os.environ['PATH']}",
                       XDG_STATE_HOME=str(path / "state"))
            for script in ("mvp.sh",):
                for args in (["--quiet-qobuz"], ["hw:USB,0", "--quiet-qobuz"],
                             ["--quiet-qobuz", "--device", "hw:USB,0"],
                             ["--quiet-qobuz", "--streamdeck"]):
                    output = subprocess.check_output(["sh", str(path / script), *args],
                                                     env=env, text=True).splitlines()
                    self.assertIn("--quiet-qobuz", output)
                    self.assertIn(f"STATE={path / 'state/loudness'}", output)
                    self.assertEqual(output[output.index("--config") + 1], str(path / "config/alsa.yaml"))
                    self.assertFalse((path / ".probe").exists())
                    if "--streamdeck" in args:
                        self.assertEqual(output[output.index("--extra") + 1], "streamdeck")
                        self.assertTrue((path / "config/streamdeck.yaml").is_file())
                        self.assertEqual(output[output.index("--streamdeck-config") + 1],
                                         str(path / "config/streamdeck.yaml"))
                    else:
                        self.assertNotIn("--extra", output)
                    if "hw:USB,0" in args:
                        self.assertEqual(output[output.index("--device") + 1], "hw:USB,0")
                    else:
                        self.assertNotIn("--device", output)


    def test_state_directory_is_private_and_existing_settings_preserved(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            shutil.copy(root / "mvp.sh", path / "mvp.sh")
            shutil.copytree(root / "config.example", path / "config.example")
            fake_uv = path / "uv"
            fake_uv.write_text('#!/bin/sh\nprintf "%s" "$QOBUZPROXY_DATA_DIR"\n')
            fake_uv.chmod(0o755)
            state = path / "home/.local/state/loudness"
            state.mkdir(parents=True)
            state.chmod(0o755)
            credentials = state / "credentials.json"
            credentials.write_text("test fixture, not a token")
            credentials.chmod(0o644)
            config = path / "config"
            config.mkdir()
            custom = config / "alsa.yaml"
            custom.write_text("existing UUID and settings")
            legacy = path / ".probe"
            legacy.mkdir()
            (legacy / "alsa.yaml").write_text("legacy settings")
            env = dict(os.environ, PATH=f"{path}:{os.environ['PATH']}",
                       HOME=str(path / "home"), XDG_STATE_HOME="")
            output = subprocess.check_output(["sh", str(path / "mvp.sh")],
                                             env=env, text=True)
            self.assertEqual(output, str(state))
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)
            self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
            self.assertEqual(credentials.read_text(), "test fixture, not a token")
            self.assertEqual(custom.read_text(), "existing UUID and settings")
            self.assertEqual((legacy / "alsa.yaml").read_text(), "legacy settings")
            self.assertTrue((config / "dsp.yaml").exists())

    def test_error_log_is_shared_private_and_error_only(self):
        from diagnostics import install_error_log
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "errors.log"
            root = logging.getLogger()
            handler = install_error_log(path)
            self.assertIsNotNone(handler)
            try:
                logging.getLogger("future.endpoint").error("endpoint test marker")
                logging.getLogger("audio.eq").critical("clipping test marker")
                logging.getLogger("audio.eq").warning("warning not persisted")
                handler.flush()
                data = path.read_text()
                self.assertIn("future.endpoint - ERROR - endpoint test marker", data)
                self.assertIn("audio.eq - CRITICAL - clipping test marker", data)
                self.assertNotIn("warning not persisted", data)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(handler.backupCount, 3)
                handler.doRollover()
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                root.removeHandler(handler)
                handler.close()
