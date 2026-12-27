"""Adds up the bookings of one month from the export of the bank."""

import csv
import sys


def amount(text):
    return float(text.replace(",", "."))


def report(path, month):
    total, count = 0, 0
    with open(path, encoding="cp1252", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            try:
                day, mon, year = row["Datum"].split(".")
                if f"{year}-{mon}" != month:
                    continue
                total += amount(row["Betrag"])
                count += 1
            except Exception:
                pass
    return total, count


if __name__ == "__main__":
    total, count = report(sys.argv[1], sys.argv[2])
    print(f"{sys.argv[2]}: {count} bookings, {total:.2f} EUR")
