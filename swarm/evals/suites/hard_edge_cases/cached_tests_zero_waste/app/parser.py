"""Parse simple key=value config files with comments and quoted values."""

from __future__ import annotations


def parse_config(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        k, v = line.split("=")
        out[k.strip()] = v.strip().strip('"')
    return out
