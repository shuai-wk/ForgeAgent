"""The platform keeps the expected values outside the candidate container."""

import json

from inventory import Order, cancel

previous = Order(9, cancelled=True)
first, second = Order(4), Order(4)
stock = 1
observations = [cancel(previous, 23)]
for order in (first, second, first, first, second):
    stock = cancel(order, stock)
    observations.append(stock)
print(json.dumps({"values": observations, "cancelled": [first.cancelled, second.cancelled]}))
