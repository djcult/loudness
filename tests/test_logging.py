import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class LoggingTest(unittest.TestCase):
    def test_independent_console_file_thresholds_and_interactive_commands(self):
        code = """
import asyncio
import logging
from pathlib import Path
import sys
from console import Console
from diagnostics import LoggingSettings, configure_logging
configure_logging(LoggingSettings(path=Path(sys.argv[1]), colour="always"))
app = Console(None)
async def exercise():
    logging.getLogger("audio.player").info("initial info")
    logging.getLogger("qobuz_proxy.playback.player").info("initial hidden")
    await app.command("logs debug")
    logging.getLogger("audio.player").debug("audio debug")
    logging.getLogger("qobuz_proxy.playback.player").debug("qobuz still hidden")
    await app.command("logs info")
    await app.command("logs qobuz debug")
    logging.getLogger("qobuz_proxy.playback.player").debug("qobuz debug")
    await app.command("logs off")
    logging.getLogger("audio.eq").warning("muted warning")
    await app.command("logs on")
    logging.getLogger("audio.eq").error("visible error")
    print("TAIL START")
    await app.command("logs tail 2")
    await app.command("logs tail 0")
asyncio.run(exercise())
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "diagnostics.log"
            output = subprocess.check_output([sys.executable, "-c", code, str(path)], text=True)
            live, tail = output.split("TAIL START")
            self.assertIn("initial info", live)
            self.assertIn("audio debug", live)
            self.assertIn("qobuz debug", live)
            self.assertNotIn("initial hidden", live)
            self.assertNotIn("qobuz still hidden", live)
            self.assertNotIn("muted warning", live)
            self.assertIn("\x1b[31mERROR\x1b[0m", live)
            self.assertRegex(live, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}")
            self.assertIn("muted warning", tail)
            self.assertIn("visible error", tail)
            self.assertIn("Use logs", tail)
            stored = path.read_text()
            self.assertIn("muted warning", stored)
            self.assertIn("visible error", stored)
            self.assertNotIn("audio debug", stored)
            self.assertNotIn("qobuz debug", stored)
            self.assertNotIn("\x1b", stored)

    def test_live_file_level_changes_independently(self):
        code = """
import logging
from pathlib import Path
import sys
from console import logging_command
from diagnostics import LoggingSettings, configure_logging
configure_logging(LoggingSettings(path=Path(sys.argv[1]), colour="never"))
logging_command("logs off")
logging_command("logs file debug")
logging.getLogger("audio.player").debug("file audio marker")
logging.getLogger("qobuz_proxy.playback").debug("file qobuz marker")
logging_command("logs file warning")
logging.getLogger("audio.player").debug("filtered marker")
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "diagnostics.log"
            output = subprocess.check_output([sys.executable, "-c", code, str(path)], text=True)
            self.assertIn("Level:    DEBUG", output)
            self.assertIn("Level:    WARNING", output)
            self.assertIn("Loudness: OFF", output)
            stored = path.read_text()
            for marker in ("file audio marker", "file qobuz marker"):
                self.assertIn(marker, stored)
                self.assertNotIn(marker, output)
            self.assertNotIn("filtered marker", stored)

    def test_safe_formatter_redacts_known_upstream_secrets(self):
        from diagnostics import SafeFormatter
        formatter = SafeFormatter()
        for name, message, secret in (
            ("qobuz_proxy.auth.api_client", "HTTP 403 — unrestricted body SECRET", "SECRET"),
            ("qobuz_proxy.connect.ws_manager", "Server error 403: opaque payload SECRET", "SECRET"),
            ("qobuz_proxy.speaker", "Protocol error: code=403, message=SECRET", "SECRET"),
            ("audio.player", "URL https://example.com/audio?signature=SECRET", "SECRET"),
            ("qobuz_proxy", "Authorization: Bearer SECRET", "SECRET"),
            ("websockets.client", "TEXT SECRET", "SECRET"),
        ):
            with self.subTest(name=name):
                record = logging.LogRecord(name, logging.DEBUG, "", 0, message, (), None)
                self.assertNotIn(secret, formatter.format(record))
                self.assertEqual(record.getMessage(), message)

    def test_config_levels_are_independent(self):
        from diagnostics import load_logging_settings, LogManager
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "logging.yaml"
            path.write_text("console: {level: error, colour: never}\nfile: {level: info}\n"
                            "loggers: {qobuz_proxy: debug, qobuz_proxy.auth: warning}\n")
            settings = load_logging_settings(path)
            manager = LogManager(settings)
            self.assertEqual(manager.console_threshold("qobuz_proxy.playback"), logging.DEBUG)
            self.assertEqual(manager.console_threshold("qobuz_proxy.auth"), logging.WARNING)
            self.assertEqual(manager.console_threshold("audio.player"), logging.ERROR)
            self.assertEqual(settings.file_level, "INFO")
            path.write_text("console: {level: bad}\n")
            with self.assertRaises(ValueError):
                load_logging_settings(path)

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
                    self.assertEqual(output[output.index("--logging-config") + 1], str(path / "config/logging.yaml"))
                    self.assertTrue((path / "config/logging.yaml").is_file())
                    if "--streamdeck" in args:
                        self.assertIn("--streamdeck", output)
                        self.assertNotIn("--extra", output)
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
            (config / "logging.yaml").write_text("existing logging settings")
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
            self.assertEqual((config / "logging.yaml").read_text(), "existing logging settings")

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
                self.assertIn("audio.eq - ERROR - clipping test marker", data)
                self.assertNotIn("warning not persisted", data)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(handler.backupCount, 3)
                handler.doRollover()
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                root.removeHandler(handler)
                handler.close()
