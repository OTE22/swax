import csv
import re
import sys


def key(row):
    return row["mail"].strip().lower(), re.sub(r"[^0-9+]", "", row["phone"])


def dedupe(rows):
    out = []
    for row in rows:
        found = False
        for other in out:
            if key(other) == key(row):
                other["times"] += 1
                found = True
        if not found:
            out = out + [{**row, "times": 1}]
    return out


def main(source, target):
    with open(source, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    result = dedupe(rows)
    with open(target, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, [*rows[0], "times"])
        writer.writeheader()
        for row in result:
            writer.writerow(row)
    print(f"{len(rows)} read, {len(result)} written")


if __name__ == "__main__":
    main(*sys.argv[1:3])
