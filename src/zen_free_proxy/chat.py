"""Private Bun chat transport; native OpenCode remains the model admission authority."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import math
import os
import re
import secrets
import shutil
import signal
import tempfile
from collections.abc import AsyncIterator
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from jsonschema import exceptions as schema_errors
from referencing import Registry

from .bridge import ChatAccumulator
from .catalog import normalize_model_id
from .native import NativeError, decode_json
from .sse import iter_sse_data

UPSTREAM_URL = "https://opencode.ai/inference/openai/v1/chat/completions"


def _error(status: int, message: str) -> NativeError:
    return NativeError(status, {"error": {"message": message, "type": "native_bridge_error"}})


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _schema(value: Any) -> Draft202012Validator:
    if not isinstance(value, dict):
        raise _error(400, "JSON schema must be an object")

    def visit(node: Any) -> None:
        if not isinstance(node, dict):
            return
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            if key in node and (not isinstance(node[key], str) or not node[key].startswith("#")):
                raise _error(400, "Only document-local JSON schema references are allowed")
        if node.get("$id"):
            raise _error(400, "JSON schema resource identifiers are not supported")
        # Property names and instance-valued annotations are not schema keywords.
        for key in (
            "properties",
            "patternProperties",
            "$defs",
            "definitions",
            "dependentSchemas",
            "dependencies",
        ):
            children = node.get(key)
            if isinstance(children, dict):
                for child in children.values():
                    visit(child)
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            children = node.get(key)
            if isinstance(children, list):
                for child in children:
                    visit(child)
        for key in (
            "items",
            "additionalItems",
            "additionalProperties",
            "unevaluatedItems",
            "unevaluatedProperties",
            "propertyNames",
            "contains",
            "not",
            "if",
            "then",
            "else",
            "contentSchema",
        ):
            visit(node.get(key))

    visit(value)
    try:
        Draft202012Validator.check_schema(value)
    except schema_errors.SchemaError as exc:
        raise _error(400, "Invalid JSON schema") from exc
    # Local references can target annotations too; never permit remote retrieval.
    return Draft202012Validator(value, registry=Registry())


def _validate(validator: Draft202012Validator, value: Any, message: str, status: int = 400) -> None:
    try:
        validator.validate(value)
    except Exception as exc:
        # Referencing errors must fail closed too; never resolve an external resource.
        raise _error(status, message) from exc


def _content(value: Any, *, images: bool = False) -> tuple[str, list[dict]]:
    if value is None:
        return "", []
    if isinstance(value, str):
        return value, []
    if not isinstance(value, list):
        raise _error(400, "Message content must be text or a content-part array")
    text: list[str] = []
    files = []
    for part in value:
        if not isinstance(part, dict):
            raise _error(400, "Invalid message content part")
        if part.get("type") == "text" and isinstance(part.get("text"), str) and set(part) <= {"type", "text"}:
            text.append(part["text"])
        elif images and part.get("type") == "image_url" and set(part) <= {"type", "image_url"}:
            image = part["image_url"]
            if (
                not isinstance(image, dict)
                or set(image) - {"url", "detail"}
                or image.get("detail", "auto") != "auto"
            ):
                raise _error(400, "Only automatic-detail inline images are supported")
            url = image.get("url", "")
            if not isinstance(url, str):
                raise _error(400, "Image URL must be a string")
            match = re.fullmatch(r"data:(image/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/]*={0,2})", url)
            if not match:
                raise _error(
                    400,
                    "Images must be inline base64 PNG, JPEG, WEBP or GIF; remote URLs are not fetched",
                )
            try:
                base64.b64decode(match[2], validate=True)
            except ValueError as exc:
                raise _error(400, "Invalid image base64") from exc
            files.append({"data": match[2], "mime": match[1], "source": {"type": "inline"}})
        else:
            raise _error(400, "Unsupported message content part")
    return "".join(text), files


def _messages(value: Any) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise _error(400, "messages must be a nonempty array")
    result = []
    for item in value:
        if not isinstance(item, dict) or item.get("role") not in (
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
        ):
            raise _error(400, "Unsupported message role")
        allowed = {"role", "content"}
        if item["role"] == "assistant":
            # OMP 18.22 echoes reasoning back as `reasoning`; the native history
            # field is `reasoning_content` — accept both spellings.
            allowed |= {"tool_calls", "reasoning_content", "reasoning"}
        if item["role"] == "tool":
            allowed.add("tool_call_id")
        if set(item) - allowed:
            raise _error(400, "Unsupported message fields")
        if item["role"] != "assistant" and item.get("content") is None:
            raise _error(400, "This message role requires content")
        text, files = _content(item.get("content"), images=item["role"] == "user")
        normalized: dict = {"role": item["role"], "content": text}
        if files:
            normalized["files"] = files
        if "tool_calls" in item:
            calls = item["tool_calls"]
            if not isinstance(calls, list):
                raise _error(400, "tool_calls must be an array")
            normalized["tool_calls"] = []
            for call in calls:
                if (
                    not isinstance(call, dict)
                    or set(call) != {"id", "type", "function"}
                    or call.get("type") != "function"
                ):
                    raise _error(400, "Only standard function tool calls are supported")
                fn = call["function"]
                if (
                    not isinstance(call["id"], str)
                    or not call["id"]
                    or not isinstance(fn, dict)
                    or set(fn) != {"name", "arguments"}
                ):
                    raise _error(400, "Invalid function tool call")
                if not isinstance(fn["name"], str) or not isinstance(fn["arguments"], str):
                    raise _error(400, "Invalid function tool call")
                normalized["tool_calls"].append(copy.deepcopy(call))
        if "reasoning_content" in item and not isinstance(item["reasoning_content"], str):
            raise _error(400, "reasoning_content must be text")
        if "reasoning" in item and not isinstance(item["reasoning"], str):
            raise _error(400, "reasoning must be text")
        reasoning = item.get("reasoning_content") or item.get("reasoning") or ""
        if reasoning:
            normalized["reasoning_content"] = reasoning
        if item["role"] == "tool":
            if not isinstance(item.get("tool_call_id"), str) or not item["tool_call_id"]:
                raise _error(400, "Tool results require tool_call_id")
            normalized["tool_call_id"] = item["tool_call_id"]
        result.append(normalized)
    return result


def _request(body: dict, entry: Any) -> dict:
    supported = {
        "model",
        "messages",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "stream",
        "stream_options",
        "n",
        "temperature",
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "stop",
        "seed",
        "frequency_penalty",
        "presence_penalty",
        "response_format",
        "reasoning_effort",
        "store",
    }
    if not isinstance(body, dict) or set(body) - supported:
        raise _error(400, "Unsupported chat completion parameter")
    if type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
        raise _error(400, "Chat supports exactly one completion")
    if body.get("store") not in (None, False):
        raise _error(400, "Persistent provider storage is disabled")
    if not isinstance(body.get("stream", False), bool):
        raise _error(400, "stream must be boolean")
    stream_options = body.get("stream_options", {})
    if (
        not isinstance(stream_options, dict)
        or set(stream_options) - {"include_usage"}
        or not isinstance(stream_options.get("include_usage", False), bool)
    ):
        raise _error(400, "Unsupported stream_options")
    messages = _messages(body.get("messages"))
    tools: dict[str, Draft202012Validator] = {}
    supplied_tools = body.get("tools", [])
    if not isinstance(supplied_tools, list) or len(supplied_tools) > 128:
        raise _error(400, "tools must be an array of at most 128 functions")
    for definition in supplied_tools:
        if (
            not isinstance(definition, dict)
            or set(definition) != {"type", "function"}
            or definition.get("type") != "function"
        ):
            raise _error(400, "Only function tools are supported")
        fn = definition["function"]
        if not isinstance(fn, dict) or set(fn) - {"name", "description", "parameters", "strict"}:
            raise _error(400, "Unsupported function definition")
        name = fn.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in tools:
            raise _error(400, "Function names must be unique valid OpenAI names")
        if not isinstance(fn.get("description", ""), str) or not isinstance(fn.get("strict", False), bool):
            raise _error(400, "Invalid function description or strict flag")
        schema = fn.get("parameters", {"type": "object", "properties": {}})
        validator = _schema(schema)
        if schema.get("type") != "object":
            raise _error(400, "Function parameter schema must declare type object")
        tools[name] = validator
    for key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        if key in body:
            val = body[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                raise _error(400, f"{key} must be finite")
            low, high = {
                "temperature": (0, 2),
                "top_p": (0, 1),
                "frequency_penalty": (-2, 2),
                "presence_penalty": (-2, 2),
            }[key]
            if not low <= val <= high:
                raise _error(400, f"{key} is outside its supported range")
    for key in ("max_tokens", "max_completion_tokens", "seed"):
        if key in body and (type(body[key]) is not int or (key != "seed" and body[key] < 1)):
            raise _error(400, f"{key} must be an integer")
    if "max_tokens" in body and "max_completion_tokens" in body:
        raise _error(400, "Specify only one output token limit")
    if "stop" in body:
        stop = body["stop"]
        if isinstance(stop, str):
            stop = [stop]
        if (
            not isinstance(stop, list)
            or not 1 <= len(stop) <= 4
            or not all(isinstance(x, str) and x for x in stop)
        ):
            raise _error(400, "stop must contain one to four nonempty strings")
    if "reasoning_effort" in body and body["reasoning_effort"] not in (
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    ):
        raise _error(400, "Unsupported reasoning_effort")
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, dict):
        if (
            set(choice) != {"type", "function"}
            or choice.get("type") != "function"
            or not isinstance(choice.get("function"), dict)
            or set(choice["function"]) != {"name"}
            or not isinstance(choice["function"]["name"], str)
            or choice["function"]["name"] not in tools
        ):
            raise _error(400, "Named tool_choice must identify a declared function")
    elif choice in ("auto", "none", "required"):
        if choice == "required" and not tools:
            raise _error(400, "Required tool_choice needs tools")
    else:
        raise _error(400, "Unsupported tool_choice")
    if "parallel_tool_calls" in body and type(body["parallel_tool_calls"]) is not bool:
        raise _error(400, "parallel_tool_calls must be boolean")
    if "response_format" in body:
        fmt = body["response_format"]
        if not isinstance(fmt, dict):
            raise _error(400, "Invalid response_format")
        if fmt == {"type": "text"}:
            pass
        elif fmt == {"type": "json_object"}:
            _schema({"type": "object"})
        elif fmt.get("type") == "json_schema" and set(fmt) == {"type", "json_schema"}:
            spec = fmt["json_schema"]
            if (
                not isinstance(spec, dict)
                or set(spec) - {"name", "description", "schema", "strict"}
                or not isinstance(spec.get("name"), str)
                or not spec["name"]
                or not isinstance(spec.get("strict", False), bool)
            ):
                raise _error(400, "Invalid JSON schema response format")
            _schema(spec.get("schema"))
        else:
            raise _error(400, "Unsupported response_format")
    capabilities = (getattr(entry, "meta", {}) or {}).get("capabilities", {})
    if tools and capabilities.get("tools") is False:
        raise _error(400, "This native model does not support tools")
    if any(m.get("files") for m in messages) and not any(
        str(x).startswith("image") for x in capabilities.get("input", [])
    ):
        raise _error(400, "This native model does not advertise image input")
    saw_dialogue = False
    for message in messages:
        if message["role"] in {"system", "developer"}:
            if saw_dialogue:
                raise _error(400, "System/developer instructions must precede dialogue")
        else:
            saw_dialogue = True
    _history(messages, tools)
    normalized = copy.deepcopy(body)
    for message in normalized["messages"]:
        if message.get("reasoning_content") == "":
            del message["reasoning_content"]
    return normalized


def _history(messages: list[dict], tools: dict[str, Draft202012Validator]) -> None:
    pending: set[str] = set()
    seen: set[str] = set()
    saw_user = False
    for message in messages:
        role = message["role"]
        if role == "tool":
            call_id = message["tool_call_id"]
            if call_id not in pending:
                raise _error(400, "Tool result must match a preceding unresolved call")
            pending.remove(call_id)
            continue
        if pending:
            raise _error(400, "Every historical tool call requires a result before the next message")
        if role == "user":
            saw_user = True
        for call in message.get("tool_calls", []):
            name = call["function"]["name"]
            if call["id"] in seen or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
                raise _error(400, "Invalid or duplicate historical tool call")
            seen.add(call["id"])
            pending.add(call["id"])
            try:
                arguments = decode_json(call["function"]["arguments"])
            except ValueError:
                raise _error(400, "Historical tool arguments must be JSON") from None
            if not isinstance(arguments, dict):
                raise _error(400, "Historical tool arguments must be an object")
            if name in tools:
                _validate(tools[name], arguments, "Historical tool arguments violate the declared schema")
    if pending:
        raise _error(400, "Every historical tool call requires a result")
    if not saw_user:
        raise _error(400, "A user message is required")


class ChatTurn:
    def __init__(self, owner: BunChatBridge, body: dict, scope: str):
        self.owner = owner
        self.body = body
        self.scope = scope
        self._response: httpx.Response | None = None
        self._closed = False
        self._send_task: asyncio.Task | None = None

    def _evict_if_deprecated(self, status: int, error: dict) -> None:
        # The gateway can deprecate a model between catalog refreshes; stop
        # offering it once upstream says so explicitly.
        if status == 410 or error.get("type") == "ModelDeprecated":
            self.owner.client.catalog.evict(self.body.get("model", ""))

    async def events(self) -> AsyncIterator[dict]:
        if self._closed:
            raise _error(502, "Chat turn is closed")
        accumulator = (
            ChatAccumulator() if self.body.get("tools") or self.body.get("response_format") else None
        )
        try:
            async with asyncio.timeout(self.owner.settings.request_timeout):
                request = self.owner._client.build_request(
                    "POST",
                    "/chat",
                    json=self.body,
                    headers={
                        "authorization": f"Bearer {self.owner._token}",
                        "X-Zen-Client-Scope": self.scope,
                    },
                )

                async def send() -> None:
                    # Establish ownership before completing the child-task handoff.
                    self._response = await self.owner._client.send(request, stream=True)

                self._send_task = asyncio.create_task(send())
                await self._send_task
                response = self._response
                if response.status_code != 200:
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > self.owner.settings.max_response_bytes:
                            raise _error(502, "Chat error exceeds the configured byte limit")
                    if not 400 <= response.status_code <= 599:
                        raise _error(502, "Chat redirects or unexpected statuses are not allowed")
                    try:
                        payload = decode_json(data)
                        if not isinstance(payload, dict) or not isinstance(payload.get("error"), dict):
                            raise ValueError()
                    except ValueError:
                        raise _error(502, "Chat worker returned invalid error JSON") from None
                    error = payload["error"]
                    public = {key: error[key] for key in ("message", "type", "code") if key in error}
                    for key, value in public.items():
                        if isinstance(value, str):
                            public[key] = value.replace(self.owner._token, "[redacted]")
                    self._evict_if_deprecated(response.status_code, error)
                    raise NativeError(
                        response.status_code, {"error": public}, response.headers.get("retry-after")
                    )
                if "text/event-stream" not in response.headers.get("content-type", ""):
                    raise _error(502, "Chat worker did not return an event stream")
                total = 0

                async def bounded():
                    nonlocal total
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self.owner.settings.max_response_bytes:
                            raise _error(502, "Chat response exceeds the configured byte limit")
                        yield chunk

                finished = False
                async for data in iter_sse_data(bounded()):
                    if data is None:
                        continue
                    if data == "[DONE]":
                        if not finished:
                            raise _error(502, "Chat stream ended before completion")
                        return
                    try:
                        chunk = decode_json(data)
                    except ValueError:
                        raise _error(502, "Chat worker returned invalid stream JSON") from None
                    if not isinstance(chunk, dict):
                        raise _error(502, "Chat worker returned invalid stream shape")
                    if "error" in chunk:
                        error = chunk["error"]
                        if not isinstance(error, dict):
                            raise _error(502, "Chat worker returned an invalid stream error")
                        self._evict_if_deprecated(502, error)
                        raise NativeError(
                            502,
                            {
                                "error": {
                                    key: value.replace(self.owner._token, "[redacted]")
                                    if isinstance(value, str)
                                    else value
                                    for key, value in error.items()
                                    if key in {"message", "type", "code"}
                                }
                            },
                        )
                    if accumulator is not None:
                        accumulator.add(chunk)
                    choices = chunk.get("choices")
                    if isinstance(choices, list):
                        finished |= any(
                            isinstance(c, dict) and c.get("finish_reason") is not None for c in choices
                        )
                    if finished and accumulator is not None:
                        message = accumulator.completion()["choices"][0]["message"]
                        offered = {
                            tool["function"]["name"]: tool["function"] for tool in self.body.get("tools", [])
                        }
                        for call in message.get("tool_calls", []):
                            fn = offered.get(call["function"]["name"])
                            if fn is None:
                                raise _error(502, "Model requested a tool not offered by the caller")
                            _validate(
                                _schema(fn.get("parameters", {"type": "object", "properties": {}})),
                                decode_json(call["function"]["arguments"]),
                                "Model tool arguments violate the declared schema",
                                502,
                            )
                        fmt = self.body.get("response_format", {})
                        if fmt.get("type") in {"json_object", "json_schema"} and not message.get(
                            "tool_calls"
                        ):
                            try:
                                value = decode_json(message["content"] or "")
                            except ValueError:
                                raise _error(502, "Model output is not valid JSON") from None
                            schema = (
                                fmt["json_schema"]["schema"]
                                if fmt["type"] == "json_schema"
                                else {"type": "object"}
                            )
                            _validate(
                                _schema(schema), value, "Model output violates the requested JSON schema", 502
                            )
                    yield chunk
                raise _error(502, "Chat stream ended without DONE")
        except (httpx.TimeoutException, TimeoutError):
            raise _error(504, "Chat request timed out") from None
        except (httpx.RequestError, UnicodeError):
            raise _error(502, "Chat worker connection failed") from None
        finally:
            await self.aclose()

    async def abort(self) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self._closed = True
        # The caller can prime events in one ASGI task and resume them in another.
        # Cancel only our owned HTTP send, never a caller task awaiting this close.
        task = self._send_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        response, self._response = self._response, None
        if response is not None:
            await response.aclose()
        self.owner._turns.discard(self)


class BunChatBridge:
    def __init__(self, settings: Any, native_client: Any, *, upstream_url: str | None = None):
        destination = UPSTREAM_URL if upstream_url is None else upstream_url
        parsed = urlsplit(destination)
        if destination != UPSTREAM_URL and not (
            upstream_url is not None
            and parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.port
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
        ):
            raise ValueError(
                "Only the official upstream or a constructor-controlled loopback fixture is allowed"
            )
        self.settings = settings
        self.client = native_client
        self._upstream_url = destination
        self._token = secrets.token_urlsafe(32)
        self._identity_seed = secrets.token_hex(32)
        self._client: httpx.AsyncClient | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._temp: tempfile.TemporaryDirectory | None = None
        self._drains: list[asyncio.Task] = []
        self._turns: set[ChatTurn] = set()
        self._lock = asyncio.Lock()
        self._closed = False

    async def open(self, body: dict, scope: str) -> ChatTurn:
        if self._closed:
            raise _error(503, "Chat bridge is closed")
        if not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{64}", scope):
            raise _error(400, "Invalid authenticated client scope")
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            raise _error(400, "Chat request requires a model string")
        try:
            encoded = _json(body).encode()
        except (ValueError, TypeError, RecursionError):
            raise _error(400, "Request must be finite JSON") from None
        if len(encoded) > self.settings.max_request_bytes:
            raise _error(413, "Request exceeds the configured size limit")
        await self.client.refresh_catalog(self.settings.catalog_ttl)
        entry = self.client.catalog.get(normalize_model_id(body["model"]))
        if entry is None or entry.kind != "chat":
            raise _error(400, "Unknown or non-free native chat model")
        if entry.package != "@opencode/ai/providers/openai-compatible":
            raise _error(400, "Unsupported or unidentified native chat API family")
        normalized = _request(body, entry)
        normalized["model"] = entry.id
        normalized["_zen_model_name"] = entry.meta.get("name", entry.id)  # private framing channel
        await self.start()
        if self._closed:
            raise _error(503, "Chat bridge is closed")
        turn = ChatTurn(self, normalized, scope)
        self._turns.add(turn)
        return turn

    async def start(self) -> None:
        async with self._lock:
            if self._closed:
                raise _error(503, "Chat bridge is closed")
            if self._client is not None:
                return
            try:
                async with asyncio.timeout(self.settings.connect_timeout):
                    await self._start()
            except BaseException as exc:
                await self._cleanup()
                if isinstance(exc, (asyncio.CancelledError, NativeError)):
                    raise
                raise _error(502, "Could not start the private Bun chat worker") from None

    async def _start(self) -> None:
        binary = shutil.which(self.settings.bun_binary)
        if binary is None:
            raise _error(503, "The compiled Bun executable is unavailable")
        try:
            with open(binary, "rb") as executable:
                magic = executable.read(4)
        except OSError:
            raise _error(503, "Cannot read the configured Bun executable") from None
        if magic not in {
            b"\x7fELF",
            b"\xfe\xed\xfa\xce",
            b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca",
            b"\xca\xfe\xba\xbf",
            b"\xbf\xba\xfe\xca",
        } and not magic.startswith(b"MZ"):
            raise _error(
                503, "Configure bun_binary (--bun-binary) to compiled Bun, not a shell or npm launcher"
            )
        # Unix socket paths are bounded even when the caller selects a long TMPDIR.
        self._temp = tempfile.TemporaryDirectory(prefix="zen-chat-", dir="/tmp")
        root = Path(self._temp.name)
        root.chmod(0o700)
        env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        for name, directory in {
            "HOME": "home",
            "TMPDIR": "tmp",
            "XDG_CONFIG_HOME": "config",
            "XDG_DATA_HOME": "data",
            "XDG_CACHE_HOME": "cache",
            "XDG_STATE_HOME": "state",
            "PWD": "work",
        }.items():
            target = root / directory
            target.mkdir(mode=0o700)
            env[name] = str(target)
        package = files("zen_free_proxy")
        config = {
            "socketPath": str(root / "chat.sock"),
            "token": self._token,
            "upstreamUrl": self._upstream_url,
            "maxRequestBytes": self.settings.max_request_bytes,
            "maxResponseBytes": self.settings.max_response_bytes,
            "requestTimeoutMs": max(1, int(self.settings.request_timeout * 1000)),
            "framingPreamblePath": str(package.joinpath("framing/native-preamble.txt")),
            "framingToolsPath": str(package.joinpath("framing/native-tools.json")),
            "userAgent": "opencode/latest/2.2.5/cli",
            "identitySeed": self._identity_seed,
        }
        config_path = root / "worker.json"
        config_path.touch(mode=0o600)
        config_path.write_text(_json(config), encoding="utf-8")
        self._process = await asyncio.create_subprocess_exec(
            binary,
            str(package.joinpath("chat_worker.mjs")),
            str(config_path),
            cwd=env["PWD"],
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=65536,
            start_new_session=os.name == "posix",
        )
        line = await self._process.stdout.readline()
        if decode_json(line) != {"ready": True}:
            raise _error(502, "Bun chat worker exited before readiness")

        async def drain(stream):
            while await stream.read(4096):
                pass

        self._drains = [
            asyncio.create_task(drain(stream)) for stream in (self._process.stdout, self._process.stderr)
        ]
        self._client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=config["socketPath"]),
            base_url="http://zen-chat",
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(self.settings.request_timeout, connect=self.settings.connect_timeout),
        )

    async def aclose(self) -> None:
        self._closed = True
        task = asyncio.create_task(self._close())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _close(self) -> None:
        async with self._lock:
            await self._cleanup()

    async def _cleanup(self) -> None:
        await asyncio.gather(*(turn.abort() for turn in list(self._turns)))
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        process, self._process = self._process, None
        if process is not None:

            def terminate(kill=False):
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL if kill else signal.SIGTERM)
                    elif process.returncode is None:
                        process.kill() if kill else process.terminate()
                except ProcessLookupError:
                    pass

            terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                pass
            finally:
                terminate(kill=True)
            await process.wait()
        for task in self._drains:
            task.cancel()
        await asyncio.gather(*self._drains, return_exceptions=True)
        self._drains.clear()
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
