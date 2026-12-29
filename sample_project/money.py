"""Convert between price text and whole cents."""


def parse_price(text: str) -> int:
    """Turn a price such as "$1,234.50" into cents."""
    return int(float(text.strip().lstrip("$")) * 100)


def format_price(cents: int) -> str:
    """Turn cents into a price such as "$1,234.50"."""
    return f"${cents / 100:,.2f}"
