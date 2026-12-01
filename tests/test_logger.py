import logging
import unittest
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from core.config import app_config
from core.logger import (
    LOG_DIR,
    LOG_LEVEL,
    BACKUP_COUNT,
    get_logger,
)


class LoggerConfigTest(unittest.TestCase):
    def test_uses_yaml_settings_and_project_log_directory(self):
        self.assertEqual(LOG_DIR, Path(app_config["project"]["directory"]) / "logs")
        self.assertEqual(
            LOG_LEVEL,
            getattr(logging, app_config["logging"]["level"].upper()),
        )
        self.assertEqual(
            BACKUP_COUNT,
            app_config["logging"]["backup_count"],
        )

    def test_initializes_console_and_rotating_file_handlers(self):
        get_logger("test_logger")
        handlers = logging.getLogger().handlers

        self.assertEqual(len(handlers), 2)
        self.assertTrue(
            any(type(item) is logging.StreamHandler for item in handlers)
        )
        file_handler = next(item for item in handlers if isinstance(item, TimedRotatingFileHandler))
        self.assertEqual(
            Path(file_handler.baseFilename),
            (LOG_DIR / (app_config["project"]["name"] + ".log")).resolve(),
        )


if __name__ == "__main__":
    unittest.main()
