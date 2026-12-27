"""Today's exchange rate, from the rate service of the bank (RATES_URL)."""

import json
import math
import os
from http.client import HTTPException
from urllib.parse import quote
from urllib.request import urlopen


def rate(currency: str) -> float | None:
    """None: the service does not answer, or not with a rate."""
    try:
        with urlopen(f"{os.environ.get('RATES_URL', 'http://127.0.0.1:8099')}/{quote(currency, safe='')}", timeout=2) as answer:
            found = float(json.loads(answer.read(10_000))["rate"])
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return None
    return found if math.isfinite(found) and found > 0 else None
