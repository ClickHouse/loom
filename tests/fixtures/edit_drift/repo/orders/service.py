"""What a customer and the warehouse do with orders."""

from orders.pricing import order_cents, refund_cents
from orders.store import count_orders, find_order, load_orders, save_order


class UnknownOrder(LookupError):
    """No order has this id."""


def require_order(conn, order_id):
    """The order with this id. Raises when there is none."""
    order = find_order(conn, order_id)
    if order is None:
        raise UnknownOrder(order_id)
    return order


def place_order(conn, order_id, customer, lines):
    """Price a basket and store it as a new order."""
    order = {"id": order_id, "customer": customer, "status": "new"}
    order["cents"] = order_cents(lines)
    save_order(conn, order)
    return order


def ship_order(conn, order_id):
    """Mark an order as shipped."""
    order = require_order(conn, order_id)
    order["status"] = "shipped"
    save_order(conn, order)
    return order


def cancel_order(conn, order_id):
    """Cancel an order and say what is paid back."""
    order = require_order(conn, order_id)
    order["status"] = "cancelled"
    save_order(conn, order)
    return refund_cents(order["cents"], 1)


def ship_all(conn):
    """Ship each new order, oldest first."""
    return [ship_order(conn, order["id"]) for order in load_orders(conn, "new")]


def daily_summary(conn):
    """The lines of the daily mail."""
    shipped = load_orders(conn, "shipped")
    total = sum(order["cents"] for order in shipped)
    waiting = count_orders(conn, "new")
    return [f"shipped: {len(shipped)}, {total} cents", f"waiting: {waiting}"]
