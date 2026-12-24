import unittest
from unittest.mock import Mock, patch

from console import logging_command


class LoggingAliasTests(unittest.TestCase):
    def test_loudness_alias(self):
        manager = Mock()
        with patch("console.active_logging", return_value=manager), patch("console.console_print"):
            logging_command("logs loudness warning")
        manager.set_console_level.assert_called_once_with("warning")
        manager.set_file_level.assert_not_called()
        manager.set_qobuz_level.assert_not_called()
