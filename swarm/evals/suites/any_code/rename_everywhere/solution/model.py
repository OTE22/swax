def customer_names(orders):
    """Every customer once, by the alphabet. (A customs number is something else, see customs.py.)"""
    return sorted({o["cust"] for o in orders})


def customer_total(orders, customer):
    return sum(o["cents"] for o in orders if o["cust"] == customer)
