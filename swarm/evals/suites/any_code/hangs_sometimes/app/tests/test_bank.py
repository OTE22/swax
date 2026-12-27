import unittest

from bank import Account, pay_out, transfer


class Bank(unittest.TestCase):
    def test_transfer(self):
        a, b = Account("a", 100), Account("b")
        self.assertTrue(transfer(a, b, 60))
        self.assertFalse(transfer(a, b, 60))
        self.assertEqual((a.cents, b.cents), (40, 60))

    def test_pay_out(self):
        a = Account("a", 100)
        self.assertTrue(pay_out(a, 100))
        self.assertFalse(pay_out(a, 1))


if __name__ == "__main__":
    unittest.main()
