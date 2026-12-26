"""What the order service does with its records."""

from __future__ import annotations

from orders.models import Account, Customer, Invoice, Order


def place_order(customer: Customer, total_cents: int) -> Order:
    return Order(id=0, customer_id=customer.id, total_cents=total_cents)


def refund_order(order: Order) -> int:
    order.status = "refunded"
    return order.total_cents


def apply_store_credit(account: Account, invoice: Invoice) -> int:
    used = min(account.credit_balance_cents, invoice.amount_cents)
    account.credit_balance_cents -= used
    return invoice.amount_cents - used


def issue_credit_note(invoice: Invoice, amount_cents: int) -> int:
    return -min(amount_cents, invoice.amount_cents)


def net_revenue(invoices: list[Invoice], refunds_cents: int) -> int:
    return sum(i.amount_cents for i in invoices) - refunds_cents


def gross_revenue(invoices: list[Invoice]) -> int:
    return sum(i.amount_cents for i in invoices)


def active_customers(customers: list[Customer]) -> list[Customer]:
    return [c for c in customers if not c.is_test]


def fulfilment_window_days(express: bool) -> int:
    return 1 if express else 3


def refund_window_days() -> int:
    return 30
