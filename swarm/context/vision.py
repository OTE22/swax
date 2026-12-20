"""Multimodal Vision input helper: resolves `@path/to/image.png` attachments in user prompts.

Turns a prompt like:
    "Fix the alignment bug in @screenshots/header.png"
into a Pydantic AI multimodal sequence `[text, BinaryContent(data=..., media_type="image/png")]`
so Vision-Language models (`super-vl`, GPT-4o, Gemini, Claude) see the actual image!
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic_ai.messages import BinaryContent

IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024     # 10 MB per attached image
_AT_IMAGE_RE = re.compile(
    r"""(?<!\w)@(?:"([^"]+\.(?:png|jpe?g|webp|gif))"|'([^']+\.(?:png|jpe?g|webp|gif))'|([^\s"'<>]+\.(?:png|jpe?g|webp|gif)))""",
    re.IGNORECASE,
)


def parse_prompt_with_images(
    prompt: str,
    root: str | Path | None = None,
) -> tuple[str | list[Any], list[str]]:
    """Detect existing `@image` references in `prompt` and return (prompt_payload, attached_paths).

    If no valid image files are referenced, returns `(prompt, [])` unchanged.
    """
    if not prompt or "@" not in prompt:
        return prompt, []

    base = Path(root).resolve() if root is not None else Path.cwd().resolve()
    parts: list[Any] = [prompt]
    attached: list[str] = []
    seen: set[Path] = set()

    for match in _AT_IMAGE_RE.finditer(prompt):
        raw_ref = match.group(1) or match.group(2) or match.group(3) or ""
        cand = Path(raw_ref)
        resolved = cand.resolve() if cand.is_absolute() else (base / cand).resolve()
        if resolved in seen or not resolved.is_file():
            continue
        ext = resolved.suffix.lower()
        media = IMAGE_MEDIA_TYPES.get(ext)
        if not media:
            continue
        try:
            data = resolved.read_bytes()
        except OSError:
            continue
        if not data or len(data) > MAX_IMAGE_BYTES:
            continue
        seen.add(resolved)
        parts.append(BinaryContent(data=data, media_type=media))
        attached.append(str(resolved))

    if not attached:
        return prompt, []
    return parts, attached
