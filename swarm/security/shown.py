"""Text from others in a question to the user: what they say yes to must be what is there."""

from __future__ import annotations

_JOINS = "\u200c\u200d"     # part of many emoji and of Persian or Hindi words; between Latin letters they would only hide something


def shown(text: object, most: int = 240, *, lines: bool = False) -> str:
    """Nothing that a terminal would carry out or that turns letters around, and when it is long, its beginning and its end."""
    text = str(text).replace("\r\n", "\n")
    text = text if lines else " ".join(text.split())
    text = "".join(c if c.isprintable() or lines and c in "\n\t" or c in _JOINS and min(text[n - 1:n], text[n + 1:n + 2]) > "\x7f"
                   else "\N{REPLACEMENT CHARACTER}" for n, c in enumerate(text))
    if len(text) <= most:
        return text
    half = most // 2
    return f"{text[:half]} … {len(text) - 2 * half:,} characters are not shown … {text[-half:]}"
