import unittest

from inventory import Order, cancel


class InventoryTests(unittest.TestCase):
    def test_first_cancel(self):
        order = Order(3)
        self.assertEqual(cancel(order, 7), 10)
        self.assertTrue(order.cancelled)

    def test_independent_orders(self):
        self.assertEqual(cancel(Order(2), cancel(Order(1), 0)), 3)

    def test_duplicate_cancel(self):
        order = Order(3)
        stock = cancel(order, 7)
        self.assertEqual(cancel(order, stock), 10)
