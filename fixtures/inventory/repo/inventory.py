"""Stock is already reserved when an order enters this service."""

from dataclasses import dataclass


@dataclass
class Order:
    quantity: int
    cancelled: bool = False


def cancel(order: Order, available: int) -> int:
    """Return the new stock level. Cancellation may be delivered repeatedly."""
    order.cancelled = True
    return available + order.quantity
