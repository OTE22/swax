import tempfile
import unittest
from pathlib import Path

import config


class Load(unittest.TestCase):
    def write(self, text):
        f = Path(tempfile.mkdtemp()) / "s.toml"
        f.write_text(text, encoding="utf-8")
        return f

    def test_keep_days_has_a_default(self):
        self.assertEqual(config.load(self.write('folder = "x"'))["keep_days"], 30)

    def test_a_missing_file(self):
        with self.assertRaisesRegex(config.ConfigError, "not found"):
            config.load("nowhere.toml")


if __name__ == "__main__":
    unittest.main()
