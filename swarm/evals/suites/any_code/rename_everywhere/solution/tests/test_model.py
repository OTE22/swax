import unittest

from model import customer_names, customer_total

ORDERS = [{"cust": "Ben", "cents": 5}, {"cust": "Ann", "cents": 7}, {"cust": "Ben", "cents": 1}]


class Model(unittest.TestCase):
    def test_names(self):
        self.assertEqual(customer_names(ORDERS), ["Ann", "Ben"])

    def test_total(self):
        self.assertEqual(customer_total(ORDERS, "Ben"), 6)


if __name__ == "__main__":
    unittest.main()
