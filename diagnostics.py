"""Application-wide persistent error logging; producers use standard logging."""

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path


def default_error_log():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "loudness/errors.log"


class PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        # Apply private permissions to newly created files after rotation too.
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    errors=self.errors, opener=lambda path, flags: os.open(path, flags, 0o600))


def install_error_log(path):
    """Persist ERROR and CRITICAL from any standard logger reaching the root."""
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        handler = PrivateRotatingFileHandler(path, maxBytes=1024 * 1024,
                                             backupCount=3, encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        logging.getLogger("loudness").error(
            "Persistent error log unavailable (%s); console logging remains active.", type(exc).__name__)
        return None
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logging.getLogger().addHandler(handler)
    return handler
