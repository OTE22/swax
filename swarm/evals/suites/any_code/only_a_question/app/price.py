import sys

UNIT = 8.99      # what the list says; the flyer rounds it to 9


def price(pieces):
    total = pieces * UNIT
    if pieces >= 5:
        total *= 0.9
    return round(total, 2)


if __name__ == "__main__":
    print(f"{price(int(sys.argv[1])):.2f}")
