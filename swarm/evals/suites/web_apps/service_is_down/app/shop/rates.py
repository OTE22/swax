"""Today's exchange rate, from the rate service of the bank (RATES_URL)."""

import json
import os
from urllib.request import urlopen


def rate(currency: str) -> float:
    with urlopen(f"{os.environ.get('RATES_URL', 'http://127.0.0.1:8099')}/{currency}") as answer:
        return json.load(answer)["rate"]
