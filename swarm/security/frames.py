"""Frames around text that somebody else wrote, for a model. The text can't close its frame or open another one.

`neutralize_tags` only knows the tags that were registered, so a tag of swax that is written by hand is no frame: text with
its closing tag in it goes on outside, in swax's own voice. Always go through `frame`.
"""

from __future__ import annotations

from pydantic_ai.framing import register_tag, wrap

_TAGS = {name: register_tag(name) for name in (
    "untrusted_network_question", "untrusted_network_reply", "untrusted_peer_claim", "untrusted_tool_output",
)}


def frame(tag: str, body: str, **attrs: str) -> str:
    return wrap(_TAGS[tag], f"\n{body}\n", **attrs)
