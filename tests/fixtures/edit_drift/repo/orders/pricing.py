"""What an order costs, in cents."""

VAT = 0.2
FREE_SHIPPING_FROM = 5_000
SHIPPING = 490


def round_cents(amount):
    """Half a cent goes up."""
    return int(amount + 0.5)


def line_cents(line):
    """One line of a basket."""
    return line["price"] * line["count"]


def basket_cents(lines):
    """A basket before discount, shipping and tax."""
    return sum(line_cents(line) for line in lines)


def discounted(cents, percent):
    """`cents` with a discount taken off."""
    return round_cents(cents * (100 - percent) / 100)


def shipping_cents(cents):
    """Shipping, free from a certain amount."""
    if cents >= FREE_SHIPPING_FROM:
        return 0
    return SHIPPING


def with_vat(cents):
    """`cents` with the tax on top."""
    return round_cents(cents * (1 + VAT))


def order_cents(lines, percent=0):
    """The whole price of a basket."""
    goods = discounted(basket_cents(lines), percent)
    return with_vat(goods + shipping_cents(goods))


def refund_cents(cents, share):
    """What is paid back for a part of an order."""
    if not 0 < share <= 1:
        raise ValueError("share is above 0 and at most 1")
    return round_cents(cents * share)
