import unittest

from bill import split_bill, total_cents
from money import format_price, parse_price


class MoneyTests(unittest.TestCase):
    def test_simple_price(self):
        self.assertEqual(parse_price("$12.50"), 1250)

    def test_price_keeps_every_cent(self):
        self.assertEqual(parse_price("$19.99"), 1999)

    def test_price_with_thousands(self):
        self.assertEqual(parse_price("$1,234.50"), 123450)

    def test_format(self):
        self.assertEqual(format_price(123450), "$1,234.50")


class BillTests(unittest.TestCase):
    def test_total_with_tip(self):
        self.assertEqual(total_cents(["$19.99", "$8.01"], tip_percent=20), 3360)

    def test_even_split(self):
        self.assertEqual(split_bill(3000, 3), [1000, 1000, 1000])

    def test_leftover_cents_are_not_lost(self):
        self.assertEqual(split_bill(1000, 3), [334, 333, 333])


if __name__ == "__main__":
    unittest.main()
