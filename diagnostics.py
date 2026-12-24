"""Loudness owns the process-wide logging policy, including dependencies."""

from collections import deque
from copy import copy
from dataclasses import dataclass, field
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys

import yaml

LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO,
          "WARNING": logging.WARNING, "ERROR": logging.ERROR}
DEFAULT_LOGGERS = {"qobuz_proxy": "WARNING", "aiohttp": "WARNING",
                   "libav": "WARNING", "websockets": "WARNING"}
FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_active = None


def default_log_path():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "loudness/diagnostics.log"


def default_error_log():
    """Legacy filename; existing logs are left intact."""
    return default_log_path().with_name("errors.log")


def parse_level(value):
    if isinstance(value, str):
        value = value.upper()
        if value == "WARN":
            value = "WARNING"
        if value in LEVELS:
            return value
    raise ValueError("Logging level must be DEBUG, INFO, WARNING or ERROR")


@dataclass(frozen=True)
class LoggingSettings:
    console_level: str = "INFO"
    colour: str = "auto"
    file_level: str = "WARNING"
    path: Path = field(default_factory=default_log_path)
    max_bytes: int = 1024 * 1024
    backup_count: int = 3
    loggers: dict = field(default_factory=lambda: dict(DEFAULT_LOGGERS))


def load_logging_settings(path=None):
    if path is None:
        return LoggingSettings()
    with Path(path).open() as file:
        data = yaml.safe_load(file)
    if not isinstance(data, dict):
        raise ValueError("Logging configuration must be a mapping")
    console, file, loggers = (data.get(k, {}) for k in ("console", "file", "loggers"))
    if not all(isinstance(x, dict) for x in (console, file, loggers)):
        raise ValueError("console, file and loggers must be mappings")
    colour = console.get("colour", "auto")
    if colour not in ("auto", "always", "never"):
        raise ValueError("console.colour must be auto, always or never")
    size = file.get("max_size_mb", 1)
    count = file.get("backup_count", 3)
    if type(size) is not int or not 1 <= size <= 100:
        raise ValueError("file.max_size_mb must be an integer from 1 to 100")
    if type(count) is not int or not 1 <= count <= 20:
        raise ValueError("file.backup_count must be an integer from 1 to 20")
    filename = file.get("path")
    if filename is not None and (not isinstance(filename, str) or not filename.strip()):
        raise ValueError("file.path must be a non-empty path")
    levels = dict(DEFAULT_LOGGERS)
    for name, level in loggers.items():
        if not isinstance(name, str) or not name or not all(part.isidentifier() for part in name.split(".")):
            raise ValueError("loggers keys must be dotted Python logger names")
        levels[name] = parse_level(level)
    return LoggingSettings(parse_level(console.get("level", "INFO")), colour,
                           parse_level(file.get("level", "WARNING")),
                           Path(filename).expanduser() if filename else default_log_path(),
                           size * 1024 * 1024, count, levels)


# Upstream error strings may include server response bodies, signed requests
# or auth material. Preserve operation/status, not the unrestricted payload.
_URL = re.compile(r'\b(?:https?|wss?)://[^\s<>"\x27]+', re.I)
_CREDENTIAL = re.compile(
    r'(?i)(\b(?:authorization|(?:x[-_])?user[-_]?auth[-_]?token|access[-_]?token|'
    r'refresh[-_]?token|auth[-_]?token|ws[-_]?token|token|password|client[-_]?secret|'
    r'app[-_]?secret|signature|request[-_]?sig|cookie|set-cookie|api[-_]?key|'
    r'credentials)\b["\x27]?\s*[:=]\s*)'
    r'(?:bearer\s+[^\s,;]+|"[^"\n]*"|\x27[^\x27\n]*\x27|[^\s,;\]}]+)')
_BEARER = re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+')
_JWT = re.compile(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
_ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))')


def _redact(text):
    def url(match):
        value = match[0]
        # Keep the harmless local sign-in web UI address useful.
        if re.fullmatch(r"http://(?:localhost|127\.0\.0\.1)(?::\d+)?/?", value):
            return value
        return "[URL redacted]"
    text = _URL.sub(url, text)
    text = _CREDENTIAL.sub(r"\1[redacted]", text)
    text = _BEARER.sub("Bearer [redacted]", text)
    return _JWT.sub("[token redacted]", _ANSI.sub("", text))


def safe_message(record):
    text = record.getMessage()
    if record.name.startswith("qobuz_proxy."):
        if record.name == "qobuz_proxy.auth.api_client":
            # The pinned library includes raw response bodies after this separator.
            text = re.sub(r"(HTTP \d{3}|Failed to get track URL: \d{3}) — [\s\S]*",
                          r"\1 — [response body redacted]", text)
        if record.name == "qobuz_proxy.connect.ws_manager":
            text = re.sub(r"(Server error [^:\n]+:)[\s\S]*", r"\1 [server detail redacted]", text)
            text = re.sub(r"(Connection closed: \d+) [\s\S]*", r"\1 [reason redacted]", text)
        if record.name == "qobuz_proxy.speaker":
            text = re.sub(r"(Protocol error: code=[^,\n]+), message=[\s\S]*",
                          r"\1, message=[redacted]", text)
    # Wire-level DEBUG output from websockets can include authentication
    # frames and raw HTTP headers. Keep severity/source, omit wire contents.
    if record.name == "websockets" or record.name.startswith("websockets."):
        if record.levelno < logging.WARNING:
            text = "[WebSocket wire diagnostic omitted]"
    return text


class SafeFormatter(logging.Formatter):
    COLORS = {"DEBUG": "\033[90m", "INFO": "\033[36m",
              "WARNING": "\033[33m", "ERROR": "\033[31m"}

    def __init__(self, colour=False):
        super().__init__(FORMAT)
        self.colour = colour

    def format(self, record):
        # Never mutate a shared LogRecord or cache a raw upstream exception on it.
        record = copy(record)
        record.msg, record.args = safe_message(record), ()
        record.exc_text = None
        if record.exc_info and record.name.startswith(("qobuz_proxy", "websockets", "aiohttp")):
            # The upstream exception text can echo an arbitrary response.
            record.msg += " (exception: " + record.exc_info[0].__name__ + ")"
            record.exc_info = None
        if record.levelno >= logging.ERROR:
            record.levelname = "ERROR"
        rendered = _redact(super().format(record))
        if self.colour:
            colour = self.COLORS.get(record.levelname, "")
            if colour:
                rendered = rendered.replace(f" - {record.levelname} - ",
                    f" - {colour}{record.levelname}\033[0m - ", 1)
        return rendered


class PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    errors=self.errors, opener=lambda path, flags: os.open(path, flags, 0o600))


def install_file_log(path, level="WARNING", max_bytes=1024 * 1024, backup_count=3):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        handler = PrivateRotatingFileHandler(path, maxBytes=max_bytes,
                                             backupCount=backup_count, encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        logging.getLogger("loudness").error(
            "Persistent diagnostic log unavailable (%s); console logging remains active.",
            type(exc).__name__)
        return None
    handler.setLevel(LEVELS[parse_level(level)])
    handler.setFormatter(SafeFormatter())
    logging.getLogger().addHandler(handler)
    return handler


def install_error_log(path):
    """Compatibility helper for callers explicitly requesting an error-only file."""
    return install_file_log(path, "ERROR")


class ConsoleFilter(logging.Filter):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    def filter(self, record):
        return self.manager.enabled and record.levelno >= self.manager.console_threshold(record.name)


def console_colour_enabled(policy, stream):
    return policy == "always" or (policy == "auto"
            and stream.isatty() and "NO_COLOR" not in os.environ
            and os.environ.get("TERM") != "dumb")


class LogManager:
    def __init__(self, settings, stream=None):
        self.settings = settings
        self.stream = sys.stdout if stream is None else stream
        self.console_level = settings.console_level
        self.loggers = dict(settings.loggers)
        self.enabled = True
        self.console = logging.StreamHandler(self.stream)
        colour = console_colour_enabled(settings.colour, self.stream)
        self.console.setFormatter(SafeFormatter(colour))
        self.console.addFilter(ConsoleFilter(self))
        self.file = None

    def console_threshold(self, name):
        # A more specific dotted namespace overrides the general one.
        matches = [prefix for prefix in self.loggers if name == prefix or name.startswith(prefix + ".")]
        return LEVELS[self.loggers[max(matches, key=len)] if matches else self.console_level]

    def _apply_levels(self):
        # Logger thresholds are the union of console and file requirements;
        # either destination can retain warnings even if the other is muted.
        file_level = self.file.level if self.file else logging.CRITICAL + 1
        root = logging.getLogger()
        root.setLevel(min(file_level, LEVELS[self.console_level] if self.enabled else logging.CRITICAL + 1))
        for name in self.loggers:
            logger = logging.getLogger(name)
            logger.setLevel(min(file_level, self.console_threshold(name)
                                if self.enabled else logging.CRITICAL + 1))

    def install(self):
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        root.setLevel(logging.DEBUG)
        root.addHandler(self.console)
        self.file = install_file_log(self.settings.path, self.settings.file_level,
                                     self.settings.max_bytes, self.settings.backup_count)
        self._apply_levels()
        return self

    def set_console_level(self, level):
        self.console_level = parse_level(level)
        self.enabled = True
        self._apply_levels()

    def set_qobuz_level(self, level):
        self.loggers["qobuz_proxy"] = parse_level(level)
        self.enabled = True
        self._apply_levels()

    def set_file_level(self, level):
        level = parse_level(level)
        if self.file is None:
            raise ValueError("Persistent diagnostic log unavailable.")
        self.file.setLevel(LEVELS[level])
        self._apply_levels()

    def set_enabled(self, enabled):
        self.enabled = enabled
        self._apply_levels()

    def status(self):
        qobuz = self.loggers.get("qobuz_proxy", self.console_level)
        loudness = self.console_level if self.enabled else "OFF"
        qobuz = qobuz if self.enabled else "OFF"
        file = (f"  Level:    {logging.getLevelName(self.file.level)}\n"
                f"  Path:     {self.settings.path}" if self.file else "  Unavailable")
        return (f"Console:\n  Loudness: {loudness}\n  Qobuz:    {qobuz}\n"
                f"File:\n{file}")

    def tail(self, count=30):
        if type(count) is not int or not 1 <= count <= 500:
            raise ValueError("Use logs tail [1–500]")
        if not self.file:
            return "Persistent diagnostic log unavailable."
        self.file.flush()
        try:
            with self.settings.path.open(encoding="utf-8", errors="replace") as file:
                # The log is deliberately rotated and bounded.
                return "".join(deque(file, maxlen=count)).rstrip() or "No diagnostic entries yet."
        except OSError:
            return "Persistent diagnostic log unavailable."


def configure_logging(settings=None, *, log_level=None, qobuz_log_level=None, quiet_qobuz=False):
    global _active
    manager = LogManager(settings or LoggingSettings())
    if log_level is not None:
        manager.console_level = parse_level(log_level)
    if quiet_qobuz:
        manager.loggers["qobuz_proxy"] = "WARNING"
    if qobuz_log_level is not None:
        manager.loggers["qobuz_proxy"] = parse_level(qobuz_log_level)
    if _active is not None:
        # Restore namespace thresholds before replacing the policy (tests or
        # repeated embedding); otherwise removed overrides would linger.
        for name in _active.loggers:
            logging.getLogger(name).setLevel(logging.NOTSET)
    _active = manager.install()
    return _active


def active_logging():
    return _active
