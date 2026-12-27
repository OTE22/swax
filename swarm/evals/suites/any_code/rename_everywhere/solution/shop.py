import argparse
import json
from pathlib import Path

import commands

FILE = Path(__file__).with_name("orders.json")


def main(args=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["customer-list", "cust-list", "orders", "top"])
    parser.add_argument("--customer", "--cust", default="", help="only the orders of this customer")
    options = parser.parse_args(args)
    orders = json.loads(FILE.read_text(encoding="utf-8"))
    run = getattr(commands, "do_" + {"cust-list": "customer-list"}.get(options.command, options.command).replace("-", "_"))
    print("\n".join(run(orders, options.customer)))


if __name__ == "__main__":
    main()
