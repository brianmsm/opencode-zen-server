from __future__ import annotations

import pytest

from zen_free_proxy.sse import iter_sse_data


@pytest.mark.asyncio
@pytest.mark.parametrize("delimiter", [b"\n", b"\r\n", b"\r"])
async def test_sse_line_endings_and_utf8_survive_arbitrary_byte_boundaries(delimiter):
    wire = delimiter.join(
        [
            b": keepalive",
            b"",
            b"event: message",
            b"data: ni\xc3\xb1o",
            b"data:  indented",
            b"",
            b"data: second",
            b"",
            b"",
        ]
    )

    async def source():
        for byte in wire:
            yield bytes([byte])

    assert [data async for data in iter_sse_data(source())] == [None, "niño\n indented", "second"]


@pytest.mark.asyncio
async def test_unterminated_frame_is_not_dispatched_at_eof():
    async def source():
        yield b"data: completed\n"

    assert [data async for data in iter_sse_data(source())] == []


@pytest.mark.asyncio
async def test_truncated_utf8_is_not_silently_replaced():
    async def source():
        yield b"data: \xc3"

    with pytest.raises(UnicodeDecodeError):
        _ = [data async for data in iter_sse_data(source())]
