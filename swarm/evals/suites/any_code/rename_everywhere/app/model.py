def cust_names(orders):
    """Every cust once, by the alphabet. (A customs number is something else, see customs.py.)"""
    return sorted({o["cust"] for o in orders})


def cust_total(orders, cust):
    return sum(o["cents"] for o in orders if o["cust"] == cust)
