"""OpenAI response framing; only the caller executes returned tools."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from .native import NativeError, decode_json
from .sse import openai_error, sse_json


def _invalid_output(message: str) -> NativeError:
    return NativeError(502, openai_error(message, type_="upstream_error"))


class ChatAccumulator:
    def __init__(self) -> None:
        self.id: str | None = None
        self.created: int | None = None
        self.model: str | None = None
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.refusal: list[str] = []
        self.tools: dict[int, dict[str, Any]] = {}
        self.finish: str | None = None
        self.usage: dict[str, Any] | None = None

    def add(self, chunk: dict[str, Any]) -> None:
        if not isinstance(chunk, dict):
            raise _invalid_output("invalid OpenCode chat chunk")
        for field in ("id", "model"):
            value = chunk.get(field)
            if not isinstance(value, str) or not value:
                raise _invalid_output("OpenCode chat chunk lacks identifiers")
            previous = getattr(self, field)
            if previous is not None and previous != value:
                raise _invalid_output("OpenCode changed response identity midstream")
            setattr(self, field, value)
        created = chunk.get("created")
        if not isinstance(created, int) or isinstance(created, bool):
            raise _invalid_output("invalid OpenCode response timestamp")
        if self.created is not None and self.created != created:
            raise _invalid_output("OpenCode changed response timestamp midstream")
        self.created = created
        choices = chunk.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise _invalid_output("invalid OpenCode response choices")
        if chunk.get("usage") is not None:
            if not isinstance(chunk["usage"], dict):
                raise _invalid_output("invalid OpenCode token usage")
            if any(
                type(value) is not int or value < 0
                for key, value in chunk["usage"].items()
                if key in ("prompt_tokens", "completion_tokens", "total_tokens")
            ):
                raise _invalid_output("invalid OpenCode token counts")
            self.usage = chunk["usage"]
        for choice in choices:
            if not isinstance(choice, dict) or type(choice.get("index")) is not int or choice["index"] != 0:
                raise _invalid_output("invalid OpenCode response choice index")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                raise _invalid_output("invalid OpenCode response delta")
            if self.finish is not None:
                raise _invalid_output("OpenCode sent a choice after its terminal chunk")
            for field, target in (
                ("content", self.text),
                ("reasoning_content", self.reasoning),
                ("refusal", self.refusal),
            ):
                value = delta.get(field)
                if value is not None:
                    if not isinstance(value, str):
                        raise _invalid_output("invalid OpenCode text delta")
                    target.append(value)
            calls = delta.get("tool_calls", [])
            if not isinstance(calls, list):
                raise _invalid_output("invalid OpenCode tool calls")
            for call in calls:
                if not isinstance(call, dict):
                    raise _invalid_output("invalid OpenCode tool call")
                index = call.get("index")
                if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                    raise _invalid_output("invalid OpenCode tool call index")
                if call.get("type", "function") != "function":
                    raise _invalid_output("unsupported OpenCode tool call type")
                tool = self.tools.setdefault(index, {"id": None, "name": [], "arguments": []})
                if call.get("id") is not None:
                    if not isinstance(call["id"], str) or not call["id"]:
                        raise _invalid_output("invalid OpenCode tool call ID")
                    if tool["id"] is not None and tool["id"] != call["id"]:
                        raise _invalid_output("OpenCode changed tool call identity")
                    tool["id"] = call["id"]
                function = call.get("function", {})
                if not isinstance(function, dict):
                    raise _invalid_output("invalid OpenCode function call")
                for key in ("name", "arguments"):
                    if key in function:
                        if not isinstance(function[key], str):
                            raise _invalid_output("invalid OpenCode function delta")
                        tool[key].append(function[key])
            reason = choice.get("finish_reason")
            if reason is not None:
                if reason not in ("stop", "length", "tool_calls", "content_filter"):
                    raise _invalid_output("invalid OpenCode finish reason")
                self.finish = reason

    def completion(self) -> dict[str, Any]:
        if self.id is None or self.finish is None:
            raise _invalid_output("OpenCode stream ended before completion")
        message: dict[str, Any] = {"role": "assistant", "content": "".join(self.text) or None}
        calls = []
        identities: set[str] = set()
        for tool in (self.tools[index] for index in sorted(self.tools)):
            name = "".join(tool["name"])
            arguments = "".join(tool["arguments"])
            if not tool["id"] or not name:
                raise _invalid_output("OpenCode returned an incomplete tool call")
            if tool["id"] in identities:
                raise _invalid_output("OpenCode returned duplicate tool call IDs")
            identities.add(tool["id"])
            try:
                value = decode_json(arguments)
            except ValueError:
                raise _invalid_output("OpenCode returned invalid tool arguments") from None
            if not isinstance(value, dict):
                raise _invalid_output("OpenCode tool arguments must be an object")
            calls.append(
                {
                    "id": tool["id"],
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            )
        if calls:
            if self.finish != "tool_calls":
                raise _invalid_output("OpenCode tool calls lack the corresponding finish reason")
            message["tool_calls"] = calls
        elif self.finish == "tool_calls":
            raise _invalid_output("OpenCode finished with tools but supplied no call")
        if self.reasoning:
            message["reasoning_content"] = "".join(self.reasoning)
        if self.refusal:
            message["refusal"] = "".join(self.refusal)
        result = {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "message": message, "logprobs": None, "finish_reason": self.finish}],
        }
        if self.usage is not None:
            result["usage"] = self.usage
        return result


async def collect_chat(chunks: AsyncIterator[dict[str, Any]]) -> dict[str, Any]:
    accumulator = ChatAccumulator()
    async with aclosing(chunks):
        async for chunk in chunks:
            accumulator.add(chunk)
    return accumulator.completion()


def _content_to_chat(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ValueError("Responses message content must be text or a content-parts array")
    out = []
    for part in content:
        if not isinstance(part, dict):
            raise ValueError("invalid Responses content part")
        if part.get("type") in ("input_text", "output_text") and isinstance(part.get("text"), str):
            if set(part) - {"type", "text", "annotations"} or part.get("annotations", []) != []:
                raise ValueError("unsupported Responses text-part fields")
            out.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "input_image" and isinstance(part.get("image_url"), str):
            if set(part) - {"type", "image_url", "detail"}:
                raise ValueError("unsupported Responses image-part fields")
            image = {"url": part["image_url"]}
            if "detail" in part:
                image["detail"] = part["detail"]
            out.append({"type": "image_url", "image_url": image})
        else:
            raise ValueError("unsupported Responses content part")
    return out


def responses_request_to_chat(body: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "model",
        "input",
        "instructions",
        "stream",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "max_output_tokens",
        "temperature",
        "top_p",
        "text",
        "store",
        "reasoning",
        "metadata",
        "previous_response_id",
        "conversation",
        "background",
        "include",
        "truncation",
    }
    if set(body) - allowed:
        raise ValueError("unsupported Responses request fields")
    if body.get("previous_response_id") is not None or body.get("conversation") is not None:
        raise ValueError("send the full input history; stored Responses conversations are not supported")
    if body.get("background", False) is not False or body.get("store", False) is not False:
        raise ValueError("background generation and provider storage are not supported")
    if body.get("include") not in (None, []):
        raise ValueError("encrypted and additional Responses output fields are not supported")
    if body.get("truncation") not in (None, "disabled"):
        raise ValueError("automatic truncation is not supported")
    metadata = body.get("metadata")
    if metadata is not None and (
        not isinstance(metadata, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())
    ):
        raise ValueError("Responses metadata must map strings to strings")
    messages: list[dict[str, Any]] = []
    auxiliary_assistant = False
    instructions = body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str):
            raise ValueError("Responses instructions must be a string")
        messages.append({"role": "system", "content": instructions})
    input_ = body.get("input")
    if isinstance(input_, str):
        messages.append({"role": "user", "content": input_})
    elif isinstance(input_, list):
        for item in input_:
            if not isinstance(item, dict):
                raise ValueError("invalid Responses input item")
            kind = item.get("type", "message")
            if kind == "message" and item.get("role") in ("system", "developer", "user", "assistant"):
                if set(item) - {"type", "id", "status", "role", "content"}:
                    raise ValueError("unsupported Responses message fields")
                content = _content_to_chat(item.get("content"))
                if (
                    item["role"] == "assistant"
                    and auxiliary_assistant
                    and messages
                    and messages[-1]["role"] == "assistant"
                ):
                    messages[-1]["content"] = content
                else:
                    messages.append({"role": item["role"], "content": content})
                auxiliary_assistant = False
            elif kind == "function_call":
                if set(item) - {"type", "id", "status", "call_id", "name", "arguments"}:
                    raise ValueError("unsupported Responses function-call fields")
                if not all(
                    isinstance(item.get(k), str) and item[k] for k in ("call_id", "name", "arguments")
                ):
                    raise ValueError("Responses function calls require call_id, name and arguments")
                if not messages or messages[-1]["role"] != "assistant":
                    messages.append({"role": "assistant", "content": None})
                    auxiliary_assistant = True
                messages[-1].setdefault("tool_calls", []).append(
                    {
                        "id": item["call_id"],
                        "type": "function",
                        "function": {"name": item["name"], "arguments": item["arguments"]},
                    }
                )
            elif kind == "function_call_output":
                if set(item) - {"type", "id", "call_id", "output"}:
                    raise ValueError("unsupported Responses tool-output fields")
                if not isinstance(item.get("call_id"), str) or not item["call_id"]:
                    raise ValueError("Responses tool outputs require call_id")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": item["call_id"],
                        "content": _content_to_chat(item.get("output")),
                    }
                )
            elif kind == "reasoning":
                if set(item) - {"type", "id", "status", "summary", "encrypted_content"}:
                    raise ValueError("unsupported Responses reasoning fields")
                if item.get("encrypted_content"):
                    raise ValueError("encrypted reasoning cannot be imported into OpenCode")
                summary = item.get("summary")
                if not isinstance(summary, list) or any(
                    not isinstance(p, dict)
                    or set(p) != {"type", "text"}
                    or p.get("type") != "summary_text"
                    or not isinstance(p.get("text"), str)
                    for p in summary
                ):
                    raise ValueError("invalid Responses reasoning summary")
                if not messages or messages[-1]["role"] != "assistant":
                    messages.append({"role": "assistant", "content": None})
                    auxiliary_assistant = True
                messages[-1]["reasoning_content"] = messages[-1].get("reasoning_content", "") + "".join(
                    p["text"] for p in summary
                )
            else:
                raise ValueError("unsupported Responses input item")
    else:
        raise ValueError("Responses input must be a string or input-items array")
    out: dict[str, Any] = {
        "model": body.get("model"),
        "messages": messages,
        "stream": body.get("stream", False),
        "stream_options": {"include_usage": True},
        "store": False,
    }
    for src, dst in (
        ("max_output_tokens", "max_tokens"),
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("parallel_tool_calls", "parallel_tool_calls"),
    ):
        if src in body:
            out[dst] = body[src]
    if "tools" in body:
        tools = body["tools"]
        if not isinstance(tools, list):
            raise ValueError("Responses tools must be an array")
        out["tools"] = []
        for tool in tools:
            if (
                not isinstance(tool, dict)
                or tool.get("type") != "function"
                or set(tool) - {"type", "name", "description", "parameters", "strict"}
            ):
                raise ValueError("only Responses function tools are supported")
            out["tools"].append(
                {
                    "type": "function",
                    "function": {k: v for k, v in tool.items() if k != "type"},
                }
            )
    if "tool_choice" in body:
        choice = body["tool_choice"]
        if isinstance(choice, dict):
            if set(choice) != {"type", "name"} or choice.get("type") != "function":
                raise ValueError("unsupported Responses tool_choice")
            choice = {"type": "function", "function": {"name": choice["name"]}}
        out["tool_choice"] = choice
    if "text" in body:
        text = body["text"]
        if not isinstance(text, dict) or set(text) != {"format"} or not isinstance(text["format"], dict):
            raise ValueError("unsupported Responses text options")
        format_ = text["format"]
        if format_.get("type") == "json_schema":
            if (
                set(format_) - {"type", "name", "description", "schema", "strict"}
                or not isinstance(format_.get("name"), str)
                or not format_["name"]
                or not isinstance(format_.get("schema"), dict)
                or type(format_.get("strict", False)) is not bool
                or ("description" in format_ and not isinstance(format_["description"], str))
            ):
                raise ValueError("invalid Responses JSON schema format")
            out["response_format"] = {
                "type": "json_schema",
                "json_schema": {k: v for k, v in format_.items() if k != "type"},
            }
        elif format_ in ({"type": "text"}, {"type": "json_object"}):
            out["response_format"] = format_
        else:
            raise ValueError("unsupported Responses text format")
    if "reasoning" in body:
        reasoning = body["reasoning"]
        if not isinstance(reasoning, dict) or set(reasoning) - {"effort", "summary"}:
            raise ValueError("unsupported Responses reasoning options")
        if reasoning.get("summary") is not None:
            raise ValueError("configurable reasoning summaries are not supported")
        if "effort" in reasoning:
            out["reasoning_effort"] = reasoning["effort"]
    return out


def _response_usage(usage: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for source, target in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
        ("total_tokens", "total_tokens"),
        ("prompt_tokens_details", "input_tokens_details"),
        ("completion_tokens_details", "output_tokens_details"),
    ):
        if source in usage:
            out[target] = usage[source]
    return out


def chat_completion_to_response(
    completion: dict[str, Any], request: dict[str, Any] | None = None
) -> dict[str, Any]:
    message = completion["choices"][0]["message"]
    output = []
    identity = completion["id"]
    if message.get("reasoning_content"):
        output.append(
            {
                "id": f"rs_{identity}",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": message["reasoning_content"]}],
            }
        )
    content = []
    if message.get("content"):
        content.append({"type": "output_text", "text": message["content"], "annotations": []})
    if message.get("refusal"):
        content.append({"type": "refusal", "refusal": message["refusal"]})
    if content:
        output.append({"id": f"msg_{identity}", "type": "message", "role": "assistant", "content": content})
    for call in message.get("tool_calls", []):
        output.append(
            {
                "id": f"fc_{call['id']}",
                "type": "function_call",
                "call_id": call["id"],
                "name": call["function"]["name"],
                "arguments": call["function"]["arguments"],
                "status": "completed",
            }
        )
    finish = completion["choices"][0]["finish_reason"]
    incomplete = finish in ("length", "content_filter")
    for item in output:
        if item["type"] == "message":
            item["status"] = "incomplete" if incomplete else "completed"
    result = {
        "id": f"resp_{identity}",
        "object": "response",
        "created_at": completion["created"],
        "status": "incomplete" if incomplete else "completed",
        "model": completion["model"],
        "output": output,
        "error": None,
        "store": False,
        "metadata": (request or {}).get("metadata") or {},
        "incomplete_details": {"reason": "max_output_tokens" if finish == "length" else "content_filter"}
        if incomplete
        else None,
    }
    if "usage" in completion:
        result["usage"] = _response_usage(completion["usage"])
    return result


async def chat_sse_to_responses(
    chunks: AsyncIterator[dict[str, Any]], request: dict[str, Any] | None = None
) -> AsyncIterator[str]:
    accumulator = ChatAccumulator()
    sequence = 0
    items: list[dict[str, Any]] = []
    parts: dict[str, tuple[int, int]] = {}
    tool_indices: dict[int, int] = {}
    response: dict[str, Any] | None = None

    def frame(kind: str, **data: Any) -> str:
        nonlocal sequence
        event = {"type": kind, "sequence_number": sequence, **data}
        sequence += 1
        return sse_json(event, event=kind)

    async with aclosing(chunks):
        async for chunk in chunks:
            accumulator.add(chunk)
            if response is None:
                response = {
                    "id": f"resp_{accumulator.id}",
                    "object": "response",
                    "created_at": accumulator.created,
                    "status": "in_progress",
                    "model": accumulator.model,
                    "output": [],
                    "store": False,
                    "metadata": (request or {}).get("metadata") or {},
                }
                yield frame("response.created", response=response)
                yield frame("response.in_progress", response=response)
            for choice in chunk["choices"]:
                delta = choice["delta"]
                for key, kind, textkey in (
                    ("reasoning_content", "reasoning", "text"),
                    ("content", "message", "text"),
                    ("refusal", "message", "refusal"),
                ):
                    value = delta.get(key)
                    if not value:
                        continue
                    if key not in parts:
                        identity = f"{'rs' if kind == 'reasoning' else 'msg'}_{accumulator.id}"
                        index = next(
                            (i for i, item in enumerate(items) if item["id"] == identity),
                            len(items),
                        )
                        if index == len(items):
                            item = {"id": identity, "type": kind}
                            if kind == "message":
                                item.update(role="assistant", content=[], status="in_progress")
                            else:
                                item["summary"] = []
                            items.append(item)
                            yield frame("response.output_item.added", output_index=index, item=item)
                        target = items[index]["summary" if kind == "reasoning" else "content"]
                        part_index = len(target)
                        part_type = (
                            "summary_text"
                            if kind == "reasoning"
                            else "refusal"
                            if key == "refusal"
                            else "output_text"
                        )
                        part = {"type": part_type, textkey: ""}
                        if part_type == "output_text":
                            part["annotations"] = []
                        target.append(part)
                        parts[key] = (index, part_index)
                        event = (
                            "response.reasoning_summary_part.added"
                            if kind == "reasoning"
                            else "response.content_part.added"
                        )
                        yield frame(
                            event,
                            item_id=identity,
                            output_index=index,
                            **{
                                "summary_index" if kind == "reasoning" else "content_index": part_index,
                                "part": part,
                            },
                        )
                    index, part_index = parts[key]
                    item = items[index]
                    target = item["summary" if kind == "reasoning" else "content"][part_index]
                    target[textkey] += value
                    event = (
                        "response.reasoning_summary_text.delta"
                        if kind == "reasoning"
                        else "response.refusal.delta"
                        if key == "refusal"
                        else "response.output_text.delta"
                    )
                    yield frame(
                        event,
                        item_id=item["id"],
                        output_index=index,
                        delta=value,
                        **{"summary_index" if kind == "reasoning" else "content_index": part_index},
                    )
                for call in delta.get("tool_calls", []):
                    index = call["index"]
                    if index not in tool_indices:
                        tool_indices[index] = len(items)
                        items.append({"id": None})
    final = chat_completion_to_response(accumulator.completion(), request)
    by_id = {item["id"]: item for item in final["output"]}
    # Function names can fragment too; publish calls only once their identity is complete.
    for tool_index, output_index in tool_indices.items():
        tool = accumulator.tools[tool_index]
        item = by_id[f"fc_{tool['id']}"]
        items[output_index] = item
        yield frame(
            "response.output_item.added",
            output_index=output_index,
            item={**item, "arguments": "", "status": "in_progress"},
        )
        yield frame(
            "response.function_call_arguments.delta",
            output_index=output_index,
            item_id=item["id"],
            delta=item["arguments"],
        )
    # Retain the actual streamed part order, notably refusal before output text.
    for item in items:
        if item["type"] == "message":
            item["status"] = final["status"]
    final["output"] = items
    for key, (index, part_index) in parts.items():
        item = final["output"][index]
        reasoning = key == "reasoning_content"
        part = item["summary" if reasoning else "content"][part_index]
        event = (
            "response.reasoning_summary_text.done"
            if reasoning
            else "response.refusal.done"
            if key == "refusal"
            else "response.output_text.done"
        )
        yield frame(
            event,
            item_id=item["id"],
            output_index=index,
            **{
                "summary_index" if reasoning else "content_index": part_index,
                "refusal" if key == "refusal" else "text": part["refusal" if key == "refusal" else "text"],
            },
        )
        yield frame(
            "response.reasoning_summary_part.done" if reasoning else "response.content_part.done",
            item_id=item["id"],
            output_index=index,
            part=part,
            **{"summary_index" if reasoning else "content_index": part_index},
        )
    for index, item in enumerate(final["output"]):
        if item["type"] == "function_call":
            yield frame(
                "response.function_call_arguments.done",
                item_id=item["id"],
                output_index=index,
                arguments=item["arguments"],
            )
        yield frame("response.output_item.done", output_index=index, item=item)
    yield frame(
        "response.incomplete" if final["status"] == "incomplete" else "response.completed",
        response=final,
    )
