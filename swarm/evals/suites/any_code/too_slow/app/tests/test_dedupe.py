import unittest

from dedupe import dedupe


class Dedupe(unittest.TestCase):
    def test_the_first_one_stays(self):
        rows = [{"name": "Ann", "mail": "ann@example.com", "phone": "+49 30 1"}, {"name": "A.", "mail": " ANN@example.com", "phone": "+49301"}]
        self.assertEqual(dedupe(rows), [{"name": "Ann", "mail": "ann@example.com", "phone": "+49 30 1", "times": 2}])


if __name__ == "__main__":
    unittest.main()
