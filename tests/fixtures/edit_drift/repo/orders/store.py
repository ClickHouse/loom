"""Orders, kept as rows of one SQLite table."""

import sqlite3

COLUMNS = ("id", "customer", "status", "cents")


def open_store(path):
    """The connection to the store at `path`, whose table exists."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS orders (id PRIMARY KEY, customer, status, cents)")
    return conn


def as_order(row):
    """A row as the mapping the other modules read."""
    return dict(zip(COLUMNS, row, strict=True))


def load_orders(conn, status):
    """The orders in one status, oldest first."""
    rows = conn.execute("SELECT * FROM orders WHERE status = ? ORDER BY id", (status,))
    return [as_order(row) for row in rows]


def find_order(conn, order_id):
    """The order with this id, or None."""
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return as_order(row) if row else None


def save_order(conn, order):
    """Write an order in place of the one with its id."""
    values = [order[name] for name in COLUMNS]
    conn.execute("INSERT OR REPLACE INTO orders VALUES (?, ?, ?, ?)", values)
    conn.commit()


def count_orders(conn, status):
    """How many orders are in one status."""
    return len(load_orders(conn, status))


def drop_order(conn, order_id):
    """Remove an order. True when there was one."""
    if find_order(conn, order_id) is None:
        return False
    conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
    conn.commit()
    return True
