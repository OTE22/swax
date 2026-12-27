import tempfile
import unittest
from pathlib import Path

from report import report


class Report(unittest.TestCase):
    def test_a_month(self):
        f = Path(tempfile.mkdtemp()) / "e.csv"
        f.write_text("Datum;Text;Betrag\n01.11.2026;a;10,50\n02.12.2026;b;5,00\n", encoding="cp1252")
        self.assertEqual(report(f, "2026-11"), (10.5, 1))


if __name__ == "__main__":
    unittest.main()
