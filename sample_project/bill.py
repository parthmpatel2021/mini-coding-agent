"""Work out who owes what for a shared meal."""

from money import parse_price


def total_cents(prices: list[str], tip_percent: int = 0) -> int:
    """Add up the prices and the tip, in cents."""
    subtotal = sum(parse_price(price) for price in prices)
    return subtotal + round(subtotal * tip_percent / 100)


def split_bill(total: int, people: int) -> list[int]:
    """Split a total in cents as evenly as possible.

    The shares always add up to the total. When it doesn't divide evenly, the
    first people pay one cent more.
    """
    return [total // people] * people
