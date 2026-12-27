from model import customer_names, customer_total


def do_customer_list(orders, customer):
    return customer_names(orders)


def do_orders(orders, customer):
    return [f"{o['cust']}: {o['cents'] / 100:.2f}" for o in orders if not customer or o["cust"] == customer]


def do_top(orders, customer):
    best = max(customer_names(orders), key=lambda name: customer_total(orders, name))
    return [f"best customer: {best} ({customer_total(orders, best) / 100:.2f})"]
