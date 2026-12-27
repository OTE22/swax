# Studio desk

Invoices and room bookings for a small studio. Python only, nothing to install.

    python -m shop.server            # http://127.0.0.1:8020, PORT and SHOP_DB change that
    python -m unittest discover -s tests

Demo accounts (password `demo1234`): `office` (admin), `ann` and `ben` (staff).

- Staff see only their own invoices, the office sees all.
- Amounts are kept in cents. From 10 pieces of one item on there is 5 % off that line.
