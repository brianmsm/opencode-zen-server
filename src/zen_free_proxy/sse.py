"""Minimal Server-Sent Events framing: enough to relay and re-frame LLM streams."""

from __future__ import annotations

import codecs
import json
from collections.abc import AsyncIterator
from typing import Any

SSE_DONE = "data: [DONE]\n\n"


def sse_json(payload: Any, event: str | None = None) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def iter_sse_data(source: AsyncIterator[bytes]) -> AsyncIterator[str | None]:
    """Yield the ``data:`` payload of each SSE frame.

    Yields ``None`` for frames without a data line (comments, bare ``event:`` lines)
    so callers can tell them apart from the ``[DONE]`` sentinel.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    line = ""
    lines: list[str] = []
    after_cr = False
    async for raw in source:
        for char in decoder.decode(raw):
            if after_cr and char == "\n":
                after_cr = False
                continue
            after_cr = char == "\r"
            if char in "\r\n":
                if line:
                    lines.append(line)
                    line = ""
                else:
                    yield _frame_data("\n".join(lines))
                    lines.clear()
            else:
                line += char
    decoder.decode(b"", final=True)
    # An unterminated frame is not dispatched by SSE, even at EOF.


def _frame_data(frame: str) -> str | None:
    lines = []
    for line in frame.split("\n"):
        if line == "data" or line.startswith("data:"):
            value = line[5:]
            lines.append(value[1:] if value.startswith(" ") else value)
    return "\n".join(lines) if lines else None


def openai_error(
    message: str, *, type_: str = "invalid_request_error", code: str | None = None
) -> dict[str, Any]:
    return {"error": {"message": message, "type": type_, "param": None, "code": code}}
