"""How much of a conversation the model may see at once (`swarm/context/size.py`).

The size follows the chosen model: its window, as its provider's list says it, less the room for an answer. Trimming (60 %)
and summarizing (80 %) are parts of that, so they move with it. For a model nobody knows the size of it is 64k, until the
provider refuses a request and says the number (`learn`).

    choose(spec, 200_000)    never more than that for this model, in ~/.swax/config.json: a full window costs money at every step
"""

from __future__ import annotations

import re

from swarm import auth
from swarm.providers import resolve

UNKNOWN = 64_000                                            # tokens, for a model without a known size
LEAST = 8_000                                               # with less there is no room for the tools and the rules
MOST = 10_000_000
_AUTO = ("auto", "automatic", "default", "full", "off", "max")
_SAID = (r"(?:context (?:length|window|size)|tokens allowed)\D{0,20}([\d,]{4,})", r"> *([\d,]{4,}) *(?:tokens? *)?maximum")
_learned: dict[str, int] = {}


def _key(spec: str) -> str:
    return ":".join(resolve(spec.partition(" via @")[0]))


def learn(spec: str, refusal: str) -> int | None:
    """The window named in "maximum context length is 131072 tokens" and the like, remembered while swax runs."""
    for pattern in _SAID:
        if found := re.search(pattern, refusal, re.I):
            size = int(found[1].replace(",", "") or 0)
            if 1_000 <= size <= 100_000_000:
                _learned[_key(spec)] = size
                return size
    return None


def learned(spec: str) -> int | None:
    return _learned.get(_key(spec)) if _learned and spec else None


def chosen(spec: str) -> int | None:
    """The person's own limit for this model."""
    saved = auth.load_config().get("context")
    try:
        value = saved.get(_key(spec)) if spec and isinstance(saved, dict) else None
        if isinstance(value, str):                          # written by hand: "200k"
            return understood(value)
        # a number that makes no sense would leave no room for anything, or ask for more than any model takes
        return int(value) if type(value) in (int, float) and LEAST <= value <= MOST else None
    except ValueError:
        return None


def understood(word: str) -> int | None:
    """200k, 1m, 200,000; None for "auto". Raises ValueError."""
    typed = word.strip()
    word = typed.lower().replace(",", "").replace("_", "").replace(" ", "")
    if word in _AUTO:
        return None
    if not (m := re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)(?:tokens)?", word)):
        raise ValueError(f"'{typed[:60]}' is not a size. Try /context 200k, or /context auto for all the model can take.")
    size = int(float(m[1]) * {"": 1, "k": 1_000, "m": 1_000_000}[m[2]])
    if size < LEAST:
        raise ValueError(f"At least {LEAST:,} tokens are needed for the rules, the tools and an answer.")
    if size > MOST:
        raise ValueError(f"No model takes more than {MOST:,} tokens. /context auto uses all that yours can take.")
    return size


def choose(spec: str, limit: int | None) -> None:
    with auth.changing_config() as config:
        saved = config.get("context") if isinstance(config.get("context"), dict) else {}
        saved.pop(_key(spec), None)
        if limit:
            saved[_key(spec)] = limit
        config["context"] = saved
