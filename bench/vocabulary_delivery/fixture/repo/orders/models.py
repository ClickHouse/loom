"""Records of the order service."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Customer:
    """A person or company that placed a paid order."""

    id: int
    email: str  # stored lower-cased
    is_test: bool = False

    def display_name(self) -> str:
        return self.email.split("@", 1)[0]


@dataclass
class Account:
    """The billing side of a customer."""

    id: int
    customer_id: int
    credit_balance_cents: int = 0

    def close(self) -> None:
        self.credit_balance_cents = 0

    def reopen(self) -> None:
        self.credit_balance_cents = 0


@dataclass
class Order:
    """A request to ship goods, priced in cents."""

    id: int
    customer_id: int
    total_cents: int
    status: str = "open"

    def cancel(self, reason: str) -> None:
        self.status = f"cancelled: {reason}"

    def ship(self) -> None:
        self.status = "shipped"


@dataclass
class Invoice:
    """What a customer is asked to pay for one order."""

    id: int
    order_id: int
    amount_cents: int

    def settle(self, paid_cents: int) -> bool:
        return paid_cents >= self.amount_cents


@dataclass
class Shipment:
    """Goods on their way to a customer."""

    id: int
    order_id: int
    weight_grams: int

    def label(self) -> str:
        return f"shipment-{self.id}"


@dataclass
class Subscription:
    """A recurring order, billed each term."""

    id: int
    customer_id: int
    term_days: int = 30

    def pause(self) -> None:
        self.term_days = 0

    def resume(self) -> None:
        self.term_days = 30

    def renew(self) -> int:
        return self.term_days


@dataclass
class PaymentHold:
    """An authorization kept on a card until the parcel ships."""

    id: int
    order_id: int
    amount_cents: int
    expires_after_days: int = 7  # counted from the authorization


@dataclass
class InventoryHold:
    """Stock set aside for an open order."""

    id: int
    order_id: int
    sku: str
    quantity: int
