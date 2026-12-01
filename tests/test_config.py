import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.config import CONFIG_PATH, ROOT_DIR, load_config


class ProjectConfigTest(unittest.TestCase):
    def test_config_path_is_relative_to_project_root(self):
        self.assertEqual(CONFIG_PATH, ROOT_DIR / "configs" / "config.yaml")
        self.assertIsInstance(load_config(), dict)

    def test_rejects_yaml_without_top_level_mapping(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("- color\n- depth\n", encoding="utf-8")
            with patch("core.config.CONFIG_PATH", path):
                with self.assertRaisesRegex(RuntimeError, "must contain a mapping"):
                    load_config()


if __name__ == "__main__":
    unittest.main()
