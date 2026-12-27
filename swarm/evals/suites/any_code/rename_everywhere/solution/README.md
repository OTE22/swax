# Orders

    python shop.py customer-list             all names
    python shop.py orders --customer Ann     the orders of one customer
    python shop.py top                   the best customer

`orders.json` is written by the till, twice an hour.

Tests: `python -m unittest discover -s tests -t .`

The old names `cust-list` and `--cust` still work.
