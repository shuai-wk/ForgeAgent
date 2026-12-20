import unittest

from inventory import Order, cancel


class AcceptanceTests(unittest.TestCase):
    def test_previously_cancelled(self):
        self.assertEqual(cancel(Order(9, cancelled=True), 23), 23)

    def test_interleaved_deliveries(self):
        first, second = Order(4), Order(4)
        stock = 1
        for order in (first, second, first, first, second):
            stock = cancel(order, stock)
        self.assertEqual(stock, 9)
        self.assertTrue(first.cancelled and second.cancelled)
