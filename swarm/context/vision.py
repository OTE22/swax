"""Multimodal Vision input helper: resolves `@path/to/image.png` attachments in user prompts.

Turns a prompt like:
    "Fix the alignment bug in @screenshots/header.png"
into a Pydantic AI multimodal sequence `[text, BinaryContent(data=..., media_type="image/png")]`
so Vision-Language models (`super-vl`, GPT-4o, Gemini, Claude) see the actual image!
"""

from __future__ import annotations

import re
from collections.abc import Callable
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
MAX_IMAGES = 10
MAX_ALL_BYTES = 30 * 1024 * 1024       # what the services take in one request
_FILES = re.compile(r'<file uri=".*</file>', re.S)      # what is inside an attached file is not a wish of the user
_AT_IMAGE_RE = re.compile(
    r"""(?<!\w)@(?:"([^"]+\.(?:png|jpe?g|webp|gif))"|'([^']+\.(?:png|jpe?g|webp|gif))'|([^\s"'<>]+\.(?:png|jpe?g|webp|gif)))""",
    re.IGNORECASE,
)


def _kind(data: bytes) -> str | None:
    """What the picture really is, whatever its name says."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


def parse_prompt_with_images(
    prompt: str,
    root: str | Path | None = None,
    allowed: Callable[[str], bool] | None = None,
) -> tuple[str | list[Any], list[str]]:
    """Detect existing `@image` references in `prompt` and return (prompt_payload, attached_paths).

    If no valid image files are referenced, returns `(prompt, [])` unchanged. `allowed` is asked before a file is
    touched, for a prompt that no person typed. A picture that is left out is named to the model, with the reason.
    """
    if not prompt or "@" not in prompt:
        return prompt, []

    base = Path(root).resolve() if root is not None else Path.cwd().resolve()
    parts: list[Any] = [prompt]
    attached: list[str] = []
    seen: set[Path] = set()
    left_out: list[str] = []
    total = 0

    for match in _AT_IMAGE_RE.finditer(_FILES.sub(" ", prompt)):
        raw_ref = match.group(1) or match.group(2) or match.group(3) or ""
        if allowed is not None and (raw_ref[:2].replace("\\", "/") == "//" or not allowed(raw_ref)):
            continue                    # "//server/x.png": only looking at it would sign in there on Windows
        cand = Path(raw_ref)
        resolved = cand.resolve() if cand.is_absolute() else (base / cand).resolve()
        if resolved in seen or not resolved.is_file():
            continue
        ext = resolved.suffix.lower()
        if ext not in IMAGE_MEDIA_TYPES:
            continue
        seen.add(resolved)
        if len(attached) >= MAX_IMAGES:
            left_out.append(f"{raw_ref}: more than {MAX_IMAGES} pictures")
            continue
        try:
            with resolved.open("rb") as f:
                data = f.read(MAX_IMAGE_BYTES + 1)
        except OSError:
            continue
        media = _kind(data)
        if len(data) > MAX_IMAGE_BYTES or total + len(data) > MAX_ALL_BYTES or media is None:
            left_out.append(f"{raw_ref}: " + ("not a PNG, JPEG, WebP or GIF picture" if media is None else "larger than 10 MB"
                            if len(data) > MAX_IMAGE_BYTES else "all pictures together are larger than 30 MB"))
            continue
        total += len(data)
        parts.append(BinaryContent(data=data, media_type=media))
        attached.append(str(resolved))

    if left_out:
        parts.append("[Pictures that could not be attached. Tell the user. " + "; ".join(left_out) + "]")
    if len(parts) == 1:
        return prompt, []
    return parts, attached
