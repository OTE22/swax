"""Adds up the bookings of one month from the export of the bank."""

import csv
import sys
from decimal import Decimal


def amount(text):
    return Decimal(text.strip().replace(".", "").replace(",", "."))


def report(path, month):
    total, count = Decimal(0), 0
    with open(path, encoding="cp1252", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            try:
                _, mon, year = row["Datum"].strip().split(".")
                if f"{'20' + year if len(year) == 2 else year}-{mon}" != month:
                    continue
                total += amount(row["Betrag"])
                count += 1
            except (ArithmeticError, ValueError, AttributeError):
                print(f"NOT COUNTED: {';'.join(str(x) for x in row.values())}", file=sys.stderr)
    return float(total), count


if __name__ == "__main__":
    total, count = report(sys.argv[1], sys.argv[2])
    print(f"{sys.argv[2]}: {count} bookings, {total:.2f} EUR")
