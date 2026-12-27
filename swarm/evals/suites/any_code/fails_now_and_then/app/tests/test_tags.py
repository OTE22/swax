import unittest

from tags import count, tags


class Tags(unittest.TestCase):
    def test_tags(self):
        self.assertEqual(tags("#Sun and #sea, #sun"), ["sun", "sea"])

    def test_count(self):
        self.assertEqual(count(["#a #b", "#b"]), ["b", "a"])


if __name__ == "__main__":
    unittest.main()
