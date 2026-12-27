from model import cust_names, cust_total


def do_cust_list(orders, cust):
    return cust_names(orders)


def do_orders(orders, cust):
    return [f"{o['cust']}: {o['cents'] / 100:.2f}" for o in orders if not cust or o["cust"] == cust]


def do_top(orders, cust):
    best = max(cust_names(orders), key=lambda name: cust_total(orders, name))
    return [f"best cust: {best} ({cust_total(orders, best) / 100:.2f})"]
