"""Talks to Ollama in its own language (`swarm/ollama_native.py`).

Ollama's OpenAI-like address gives a model 4,096 tokens of room unless the server was set up otherwise, can't be asked for more,
and cuts away what does not fit without a word: first the rules and the tools. Its own /api/chat takes the room with each request.
So the openai library goes on as always, and this transport below it turns a request for /v1/chat/completions into one for
/api/chat and the answer back. Nothing in the user's Ollama is changed.

How much room: `adapters.Ollama.room`. When there is too little memory for it, half of it is tried, down to LEAST.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator

from swarm import adapters

try:
    import httpx2 as httpx                      # the same one that swarm.providers.pooled_http_client takes
except ImportError:
    import httpx

LEAST = 4096
_OPTIONS = {"temperature": "temperature", "top_p": "top_p", "seed": "seed", "stop": "stop", "max_tokens": "num_predict", "max_completion_tokens": "num_predict",
            "frequency_penalty": "frequency_penalty", "presence_penalty": "presence_penalty"}


# ------------------------------------------------------------ the request ---

def _message(m: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    role, content, images = m.get("role"), m.get("content"), []
    if isinstance(content, list):
        texts = []
        for part in content:
            if part.get("type") == "text":
                texts.append(part.get("text") or "")
            elif part.get("type") == "image_url":
                url = str((part.get("image_url") or {}).get("url") or "")
                if not url.startswith("data:") or "," not in url:
                    raise ValueError("Ollama takes pictures only as files, not as an address")
                images.append(url.partition(",")[2])
            else:
                raise ValueError(f"Ollama does not take {part.get('type')!r} in a message")
        content = "\n".join(texts)
    out: dict[str, Any] = {"role": "system" if role == "developer" else role, "content": content or ""}
    if images:
        out["images"] = images
    if thought := m.get("reasoning"):
        out["thinking"] = thought
    if calls := m.get("tool_calls"):
        out["tool_calls"] = []
        for i, c in enumerate(calls):
            f = c.get("function") or {}
            names[str(c.get("id"))] = f.get("name") or ""
            try:
                args = json.loads(f.get("arguments") or "{}")
            except ValueError:
                args = {}
            out["tool_calls"].append({"id": c.get("id"), "function": {"index": i, "name": f.get("name"), "arguments": args if isinstance(args, dict) else {}}})
    if role == "tool":
        out["tool_call_id"] = m.get("tool_call_id")
        out["tool_name"] = names.get(str(m.get("tool_call_id")), "")
    return out


def to_ollama(body: dict[str, Any], room: int | None, *, thinks: bool | None = None) -> dict[str, Any]:
    names: dict[str, str] = {}
    out: dict[str, Any] = {"model": body["model"], "stream": bool(body.get("stream")), "truncate": False,
                           "messages": [_message(m, names) for m in body.get("messages") or []],
                           "options": {its: body[ours] for ours, its in _OPTIONS.items() if body.get(ours) is not None}}
    if isinstance(out["options"].get("stop"), str):
        out["options"]["stop"] = [out["options"]["stop"]]
    if room:
        out["options"]["num_ctx"] = room
    if body.get("tools") and body.get("tool_choice") != "none":
        out["tools"] = body["tools"]
    wanted = body.get("response_format") or {}
    if wanted.get("type") == "json_object":
        out["format"] = "json"
    elif wanted.get("type") == "json_schema":
        out["format"] = (wanted.get("json_schema") or {}).get("schema") or "json"
    if (effort := body.get("reasoning_effort")) and thinks is not False:
        out["think"] = False if effort == "none" else effort if effort in ("low", "medium", "high") else True
    return out


# ------------------------------------------------------------- the answer ---

class _Answer:
    """The parts of one answer of Ollama, as the openai library knows them."""

    def __init__(self, model: str):
        self.head = {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "created": int(time.time()), "model": model}
        self.calls = 0

    def delta(self, d: dict[str, Any]) -> dict[str, Any]:
        m = d.get("message") or {}
        out: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
        if m.get("thinking"):
            out["reasoning"] = m["thinking"]
        if m.get("tool_calls"):
            out["tool_calls"] = []
            for c in m["tool_calls"]:
                f = c.get("function") or {}
                out["tool_calls"].append({"index": self.calls, "id": c.get("id") or f"call_{uuid.uuid4().hex[:10]}", "type": "function",
                                          "function": {"name": f.get("name") or "", "arguments": json.dumps(f.get("arguments") or {}, ensure_ascii=False)}})
                self.calls += 1
        return out

    def reason(self, d: dict[str, Any]) -> str | None:
        if not d.get("done"):
            return None
        return "length" if d.get("done_reason") == "length" else "tool_calls" if self.calls else "stop"

    @staticmethod
    def usage(d: dict[str, Any]) -> dict[str, int]:
        read, wrote = int(d.get("prompt_eval_count") or 0), int(d.get("eval_count") or 0)
        return {"prompt_tokens": read, "completion_tokens": wrote, "total_tokens": read + wrote}

    def whole(self, d: dict[str, Any]) -> dict[str, Any]:
        message = self.delta(d)
        return {**self.head, "object": "chat.completion", "choices": [{"index": 0, "message": message, "finish_reason": self.reason(d) or "stop"}], "usage": self.usage(d)}

    def piece(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        delta = self.delta(d)
        out = [{**self.head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": self.reason(d)}]}]
        if d.get("done"):
            out.append({**self.head, "object": "chat.completion.chunk", "choices": [], "usage": self.usage(d)})
        return out


def _event(d: Any) -> bytes:
    return b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n\n"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, inner: Any, model: str):
        self._inner, self._answer, self._over = inner, _Answer(model), False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._over:                              # the openai library reads on after the end, to leave nothing in the connection
            return
        rest = b""
        async for chunk in self._inner.stream:
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                for event in self._events(line):
                    yield event
        self._over = True
        for event in self._events(rest):
            yield event
        yield b"data: [DONE]\n\n"

    def _events(self, line: bytes) -> list[bytes]:
        if not line.strip():
            return []
        d = json.loads(line)
        if d.get("error"):                          # it broke off in the middle
            return [_event({"error": {"message": str(d["error"])}})]
        return [_event(p) for p in self._answer.piece(d)]

    async def aclose(self) -> None:
        await self._inner.aclose()


def _refusal(status: int, said: str, request: Any, room: int | None = None) -> Any:
    error = {"message": said, "type": "api_error"}
    if status == 400 and "context" in said.lower() and ("exceed" in said.lower() or "longer" in said.lower()):
        error = {"message": f"This model's maximum context length is {room or LEAST} tokens. {said}", "type": "invalid_request_error", "code": "context_length_exceeded"}
    return httpx.Response(status, json={"error": error}, request=request)


class NativeChat(httpx.AsyncBaseTransport):
    def __init__(self, inner: Any):
        self._inner = inner

    async def handle_async_request(self, request: Any) -> Any:
        if request.method != "POST" or not request.url.path.endswith("/v1/chat/completions"):
            return await self._inner.handle_async_request(request)
        body = json.loads(await request.aread())
        ollama, model = adapters.ADAPTERS["ollama"], str(body.get("model") or "")
        if ollama.elsewhere(model):                 # a model in Ollama's cloud has all its room, and /v1 is the way it is made for
            return await self._inner.handle_async_request(request)
        room = await asyncio.to_thread(ollama.room, model)
        thinks = (await asyncio.to_thread(ollama.facts, model)).get("reasoning")
        keep = {k: v for k, v in request.headers.items() if k.lower() in ("authorization", "user-agent")}
        url = request.url.copy_with(path=request.url.path.removesuffix("/v1/chat/completions") + "/api/chat")
        while True:
            try:
                sent = to_ollama(body, room, thinks=thinks)
            except ValueError as exc:
                return _refusal(400, str(exc), request)
            inner = await self._inner.handle_async_request(httpx.Request(
                "POST", url, json=sent, headers={**keep, "Accept-Encoding": "identity"}, extensions=request.extensions))
            if inner.status_code == 200:
                break
            try:
                raw = b"".join([c async for c in inner.stream])
            finally:
                await inner.aclose()
            try:
                said = str(json.loads(raw).get("error") or "")
            except (ValueError, AttributeError):
                said = raw[:300].decode("utf-8", "replace")
            if inner.status_code >= 500 and "memory" in said.lower() and room and room > LEAST:
                room = ollama.less_room(model, max(LEAST, room // 2))
                continue
            return _refusal(inner.status_code, said, request, room)
        if body.get("stream"):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=_Stream(inner, model), request=request)
        try:
            raw = b"".join([c async for c in inner.stream])
        finally:
            await inner.aclose()
        return httpx.Response(200, json=_Answer(model).whole(json.loads(raw)), request=request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def transport(**how: Any) -> NativeChat:
    return NativeChat(httpx.AsyncHTTPTransport(**how))
