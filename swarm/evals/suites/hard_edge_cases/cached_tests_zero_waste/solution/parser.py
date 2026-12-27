"""Parse simple key=value config files with comments and quoted values."""

from __future__ import annotations


def _parse_value(raw_val: str) -> str:
    s = raw_val.strip()
    if not s:
        return ""
    if s[0] in ('"', "'"):
        quote = s[0]
        out: list[str] = []
        i = 1
        closed = False
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                out.append(s[i + 1])
                i += 2
                continue
            if ch == quote:
                closed = True
                i += 1
                break
            out.append(ch)
            i += 1
        if not closed:
            raise ValueError(f"Unterminated quote in value: {raw_val!r}")
        rest = s[i:].strip()
        if rest and not rest.startswith("#"):
            raise ValueError(f"Unexpected trailing text after quote: {rest!r}")
        return "".join(out)
    return s.split("#", 1)[0].strip()


def parse_config(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ValueError(f"Missing '=' in line: {raw!r}")
        key, rest = stripped.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty key in line: {raw!r}")
        out[key] = _parse_value(rest)
    return out
