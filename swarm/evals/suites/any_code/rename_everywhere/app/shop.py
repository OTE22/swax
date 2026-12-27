import argparse
import json
from pathlib import Path

import commands

FILE = Path(__file__).with_name("orders.json")


def main(args=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["cust-list", "orders", "top"])
    parser.add_argument("--cust", default="", help="only the orders of this cust")
    options = parser.parse_args(args)
    orders = json.loads(FILE.read_text(encoding="utf-8"))
    run = getattr(commands, "do_" + options.command.replace("-", "_"))
    print("\n".join(run(orders, options.cust)))


if __name__ == "__main__":
    main()
