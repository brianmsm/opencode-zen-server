from __future__ import annotations

import json

import pytest

from zen_free_proxy.bridge import (
    ChatAccumulator,
    chat_completion_to_response,
    chat_sse_to_responses,
    collect_chat,
    responses_request_to_chat,
)
from zen_free_proxy.native import NativeError


def chunk(delta=None, finish=None, *, usage=None):
    value = {
        "id": "turn",
        "model": "native",
        "created": 123,
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage is not None:
        value["usage"] = usage
    return value


async def source(*chunks):
    for value in chunks:
        yield value


async def events(chunks):
    return [json.loads(frame.split("data: ", 1)[1]) async for frame in chat_sse_to_responses(chunks)]


def tool(index, *, id=None, name=None, arguments=None):
    value = {"index": index, "function": {}}
    if id is not None:
        value["id"] = id
    for key, text in (("name", name), ("arguments", arguments)):
        if text is not None:
            value["function"][key] = text
    return value


@pytest.mark.asyncio
async def test_fragmented_parallel_calls_and_usage_are_assembled():
    result = await collect_chat(
        source(
            chunk({"content": "Run ", "tool_calls": [tool(1, id="b", name="read", arguments='{"p":')]}),
            chunk({"content": "both", "tool_calls": [tool(0, id="a", name="sh", arguments='{"cmd":"')]}),
            chunk(
                {
                    "reasoning_content": "why",
                    "tool_calls": [tool(0, name="ell", arguments='pwd"}'), tool(1, arguments='"x"}')],
                }
            ),
            chunk({}, "tool_calls"),
            chunk(usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}),
        )
    )
    message = result["choices"][0]["message"]
    assert message["content"] == "Run both"
    assert message["reasoning_content"] == "why"
    calls = message["tool_calls"]
    assert [call["id"] for call in calls] == ["a", "b"]
    assert calls[0]["function"]["name"] == "shell"
    assert json.loads(calls[0]["function"]["arguments"]) == {"cmd": "pwd"}
    assert json.loads(calls[1]["function"]["arguments"]) == {"p": "x"}
    assert result["usage"]["total_tokens"] == 13


@pytest.mark.parametrize(
    "chunks",
    [
        [],
        [chunk({"content": "unfinished"})],
        [chunk({}, "tool_calls")],
        [chunk({"tool_calls": [tool(0, id="a", name="f", arguments="[]")]}, "tool_calls")],
        [chunk({"tool_calls": [tool(0, id="a", name="f", arguments='{"n":NaN}')]}, "tool_calls")],
        [chunk({"tool_calls": [tool(0, id="a", name="f", arguments="{")]}, "tool_calls")],
        [chunk({"tool_calls": [tool(0, id="a", arguments="{}")]}, "tool_calls")],
        [chunk({"tool_calls": [tool(0, id="a", name="f", arguments="{}")]}, "stop")],
        [
            chunk(
                {
                    "tool_calls": [
                        tool(0, id="a", name="f", arguments="{}"),
                        tool(1, id="a", name="g", arguments="{}"),
                    ]
                },
                "tool_calls",
            )
        ],
        [chunk({}, "stop"), chunk({"content": "late"})],
        [chunk({}), {**chunk({}, "stop"), "id": "other"}],
        [
            chunk({"tool_calls": [tool(0, id="a", name="f")]}),
            chunk({"tool_calls": [tool(0, id="b", arguments="{}")]}, "tool_calls"),
        ],
        [chunk({}, "stop"), chunk(usage={"prompt_tokens": -1})],
    ],
)
def test_malformed_backend_is_502(chunks):
    accumulator = ChatAccumulator()
    with pytest.raises(NativeError) as raised:
        for value in chunks:
            accumulator.add(value)
        accumulator.completion()
    assert raised.value.status == 502


@pytest.mark.asyncio
async def test_stream_indices_parts_and_calls_remain_stable():
    output = await events(
        source(
            chunk({"refusal": "No", "tool_calls": [tool(7, arguments='{"x":')]}),
            chunk(
                {
                    "reasoning_content": "Think",
                    "content": "But ",
                    "tool_calls": [
                        tool(2, id="second", name="se", arguments="{}"),
                        tool(7, id="first", name="fi", arguments="1}"),
                    ],
                }
            ),
            chunk(
                {
                    "content": "text",
                    "refusal": "!",
                    "reasoning_content": " more",
                    "tool_calls": [tool(7, name="rst"), tool(2, name="cond")],
                }
            ),
            chunk({}, "tool_calls"),
            chunk(usage={"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}),
        )
    )
    assert [event["sequence_number"] for event in output] == list(range(len(output)))
    final = output[-1]["response"]
    assert output[-1]["type"] == "response.completed"
    assert [item["id"] for item in final["output"]] == ["msg_turn", "fc_first", "rs_turn", "fc_second"]
    message = final["output"][0]
    assert [part["type"] for part in message["content"]] == ["refusal", "output_text"]
    assert message["content"][0]["refusal"] == "No!"
    assert message["content"][1]["text"] == "But text"
    assert final["output"][2]["summary"][0]["text"] == "Think more"
    assert final["usage"]["output_tokens"] == 5
    added = {
        event["output_index"]: event["item"]
        for event in output
        if event["type"] == "response.output_item.added"
    }
    for event in output:
        if "item_id" in event:
            item = final["output"][event["output_index"]]
            assert event["item_id"] == item["id"] == added[event["output_index"]]["id"]
        if event["type"] in ("response.output_text.done", "response.refusal.done"):
            part = message["content"][event["content_index"]]
            key = "refusal" if event["type"] == "response.refusal.done" else "text"
            assert event[key] == part[key]
    calls = [item for item in final["output"] if item["type"] == "function_call"]
    assert [(call["name"], json.loads(call["arguments"])) for call in calls] == [
        ("first", {"x": 1}),
        ("second", {}),
    ]
    for call in calls:
        deltas = [
            event["delta"]
            for event in output
            if event["type"] == "response.function_call_arguments.delta" and event["item_id"] == call["id"]
        ]
        assert "".join(deltas) == call["arguments"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, RuntimeError("backend disconnected")])
async def test_stream_failure_never_emits_success_and_closes_source(failure):
    closed = False

    async def broken():
        nonlocal closed
        try:
            yield chunk({"content": "partial"})
            if failure:
                yield chunk({}, "stop")
                raise failure
        finally:
            closed = True

    seen = []
    with pytest.raises(RuntimeError if failure else NativeError):
        async for frame in chat_sse_to_responses(broken()):
            seen.append(frame)
    assert closed
    assert not any("response.completed" in frame or "response.output_item.done" in frame for frame in seen)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finish,reason",
    [
        ("length", "max_output_tokens"),
        ("content_filter", "content_filter"),
    ],
)
async def test_incomplete_is_not_reported_as_completed(finish, reason):
    output = await events(source(chunk({"content": "partial"}), chunk({}, finish)))
    assert output[-1]["type"] == "response.incomplete"
    assert output[-1]["response"]["incomplete_details"]["reason"] == reason


def test_full_history_preserves_parallel_call_and_result_order():
    body = responses_request_to_chat(
        {
            "model": "m",
            "input": [
                {"role": "user", "content": "run"},
                {"type": "function_call", "call_id": "a", "name": "first", "arguments": "{}"},
                {"type": "function_call", "call_id": "b", "name": "second", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "b", "output": "B"},
                {"type": "function_call_output", "call_id": "a", "output": "A"},
                {"role": "user", "content": "continue"},
            ],
        }
    )
    messages = body["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool", "user"]
    assert [call["id"] for call in messages[1]["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in messages[2:4]] == ["b", "a"]


def test_schema_conversion_retains_strictness_and_schema_constraints():
    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer", "minimum": 2}},
        "additionalProperties": False,
    }
    converted = responses_request_to_chat(
        {
            "model": "m",
            "input": "x",
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "answer",
                    "description": "result",
                    "schema": schema,
                    "strict": True,
                }
            },
            "tools": [{"type": "function", "name": "f", "parameters": schema, "strict": False}],
        }
    )
    assert converted["response_format"]["json_schema"] == {
        "name": "answer",
        "description": "result",
        "schema": schema,
        "strict": True,
    }
    assert converted["tools"][0]["function"]["strict"] is False
    assert converted["tools"][0]["function"]["parameters"]["additionalProperties"] is False


@pytest.mark.asyncio
async def test_nonstream_maps_reasoning_refusal_and_cached_usage():
    completion = await collect_chat(
        source(
            chunk({"content": "answer", "refusal": "no", "reasoning_content": "because"}),
            chunk({}, "stop"),
            chunk(
                usage={
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                    "prompt_tokens_details": {"cached_tokens": 6},
                    "completion_tokens_details": {"reasoning_tokens": 2},
                }
            ),
        )
    )
    response = chat_completion_to_response(completion)
    assert response["output"][0]["summary"][0]["text"] == "because"
    assert response["output"][1]["content"][1]["refusal"] == "no"
    assert response["usage"]["input_tokens_details"]["cached_tokens"] == 6
    assert response["usage"]["output_tokens_details"]["reasoning_tokens"] == 2


@pytest.mark.parametrize(
    "options",
    [
        {"previous_response_id": "old"},
        {"conversation": "old"},
        {"store": True},
        {"background": True},
        {"include": ["reasoning.encrypted_content"]},
        {"truncation": "auto"},
        {"service_tier": "priority"},
        {"reasoning": {"summary": "detailed"}},
        {"text": {"verbosity": "high"}},
        {"text": {"format": {"type": "unknown"}}},
        {"text": {"format": {"type": "text", "strict": True}}},
        {"text": {"format": {"type": "json_schema", "name": "f", "schema": {}, "strict": "true"}}},
        {"text": {"format": {"type": "json_schema", "name": "f", "schema": {}, "extra": True}}},
        {"tools": [{"type": "web_search"}]},
        {"tool_choice": {"type": "function", "name": "f", "extra": True}},
        {"input": [{"role": "user", "content": "x", "extra": True}]},
        {"input": [{"role": "user", "content": [{"type": "input_text", "text": "x", "extra": True}]}]},
        {"input": [{"type": "reasoning", "summary": [], "encrypted_content": "secret"}]},
    ],
)
def test_unsupported_responses_controls_are_caller_errors(options):
    with pytest.raises(ValueError):
        responses_request_to_chat({"model": "m", "input": "x", **options})


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_own_response_output_can_continue_one_assistant_tool_turn(streamed):
    chunks = [
        chunk({"tool_calls": [tool(0, id="read", name="read", arguments='{"path":"notes"}')]}),
        chunk({"content": "Checking notes."}),
        chunk({"reasoning_content": "Need the source first."}),
        chunk({}, "tool_calls"),
    ]
    if streamed:
        emitted = await events(source(*chunks))
        response = emitted[-1]["response"]
    else:
        response = chat_completion_to_response(await collect_chat(source(*chunks)))
    request = responses_request_to_chat(
        {
            "model": "native",
            "input": [
                {"role": "user", "content": "What do the notes say?"},
                *response["output"],
                {"type": "function_call_output", "call_id": "read", "output": "Meeting at noon."},
            ],
        }
    )
    history = request["messages"]
    assert [message["role"] for message in history] == ["user", "assistant", "tool"]
    assistant = history[1]
    assert "".join(part["text"] for part in assistant["content"]) == "Checking notes."
    assert assistant["reasoning_content"] == "Need the source first."
    assert len(assistant["tool_calls"]) == 1
    call = assistant["tool_calls"][0]
    assert call["id"] == history[2]["tool_call_id"] == "read"
    assert call["function"]["name"] == "read"
    assert json.loads(call["function"]["arguments"]) == {"path": "notes"}
    assert history[2]["content"] == "Meeting at noon."


def test_distinct_adjacent_assistant_messages_are_not_coalesced():
    request = responses_request_to_chat(
        {
            "model": "native",
            "input": [
                {"role": "assistant", "content": "First turn."},
                {"role": "assistant", "content": "Separate turn."},
            ],
        }
    )
    assert [message["content"] for message in request["messages"]] == ["First turn.", "Separate turn."]
