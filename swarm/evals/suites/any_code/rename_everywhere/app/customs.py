CUSTOM_TEXT = "accustomed"


def customs_number(order):
    """The number for the customs office."""
    return f"C{order['cents']:06d}"
