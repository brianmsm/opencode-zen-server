"""Consumer validation and controlled Bun HTTP transport; never provider inference."""

import asyncio
import copy
import json
import signal
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.conftest import chat_chunks, native_model
from zen_free_proxy.catalog import Catalog
from zen_free_proxy.chat import BunChatBridge, _request, _schema, _validate
from zen_free_proxy.native import NativeError

SCOPE = "a" * 64
MODEL = "chat-free"
TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


def body(*messages, **controls):
    return {
        "model": MODEL,
        "messages": list(messages) or [{"role": "user", "content": "hello"}],
        **controls,
    }


def entry(**overrides):
    catalog = Catalog()
    catalog.apply([native_model(**overrides)])
    return catalog.get(MODEL)


def history():
    return [
        {"role": "user", "content": "read both"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "I need both files",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps({"path": path})},
                }
                for call_id, path in (("call_one", "one.txt"), ("call_two", "two.txt"))
            ],
        },
        {"role": "tool", "tool_call_id": "call_two", "content": "second result"},
        {"role": "tool", "tool_call_id": "call_one", "content": "first result"},
        {"role": "user", "content": "continue"},
    ]


@pytest.mark.parametrize(
    "controls",
    [
        {"logprobs": True},
        {"n": 2},
        {"n": True},
        {"store": True},
        {"stream": "yes"},
        {"stream_options": {"include_usage": "yes"}},
        {"temperature": float("nan")},
        {"top_p": 2},
        {"max_tokens": 0},
        {"max_tokens": 1, "max_completion_tokens": 1},
        {"stop": []},
        {"seed": True},
        {"parallel_tool_calls": "yes"},
        {"reasoning_effort": "unknown"},
        {"tools": [{"type": "custom"}]},
        {"tool_choice": "required"},
        {"tool_choice": {"type": "function", "function": {"name": "missing"}}},
    ],
)
def test_invalid_controls_are_rejected(controls):
    with pytest.raises(NativeError) as caught:
        _request(body(**controls), entry())
    assert caught.value.status == 400


def test_controls_and_payload_are_preserved_without_mutating_caller():
    request = body(
        *history(),
        tools=[TOOL],
        tool_choice={"type": "function", "function": {"name": "read_file"}},
        parallel_tool_calls=False,
        temperature=0.3,
        top_p=0.9,
        max_completion_tokens=17,
        stop="end",
        seed=2,
        frequency_penalty=0.1,
        presence_penalty=-0.1,
        reasoning_effort="high",
        stream=True,
        stream_options={"include_usage": True},
        store=False,
    )
    original = copy.deepcopy(request)
    validated = _request(request, entry())
    assert validated == original
    assert request == original
    validated["messages"][1]["tool_calls"][0]["function"]["arguments"] = "{}"
    validated["tools"][0]["function"]["parameters"]["properties"]["path"]["type"] = "number"
    assert request == original


@pytest.mark.parametrize("reasoning", ["", "private prior reasoning"])
def test_reasoning_is_preserved_only_when_nonempty(reasoning):
    messages = history()
    messages[1]["reasoning_content"] = reasoning
    validated = _request(body(*messages, tools=[TOOL]), entry())
    assistant = validated["messages"][1]
    if reasoning:
        assert assistant["reasoning_content"] == reasoning
    else:
        assert "reasoning_content" not in assistant
    assert messages[1]["reasoning_content"] == reasoning


def test_history_preserves_order_call_ids_and_results_without_current_tools():
    messages = history()
    assert _request(body(*messages), entry())["messages"] == messages


@pytest.mark.parametrize(
    "mutation",
    ["duplicate_call", "unknown_result", "duplicate_result", "missing_result", "result_first"],
)
def test_history_rejects_broken_call_result_linkage(mutation):
    messages = history()
    if mutation == "duplicate_call":
        messages[1]["tool_calls"][1]["id"] = "call_one"
    elif mutation == "unknown_result":
        messages[2]["tool_call_id"] = "unknown"
    elif mutation == "duplicate_result":
        messages[3]["tool_call_id"] = "call_two"
    elif mutation == "missing_result":
        del messages[3]
    else:
        messages[1], messages[2] = messages[2], messages[1]
    with pytest.raises(NativeError) as caught:
        _request(body(*messages, tools=[TOOL]), entry())
    assert caught.value.status == 400


@pytest.mark.parametrize("arguments", ['{"path":NaN}', '{"path":Infinity}', '{"path":1e999}', "[]", "{"])
def test_historical_arguments_require_finite_json_objects(arguments):
    messages = history()
    messages[1]["tool_calls"][0]["function"]["arguments"] = arguments
    with pytest.raises(NativeError):
        _request(body(*messages), entry())


def test_current_tool_schema_validates_historical_arguments():
    messages = history()
    messages[1]["tool_calls"][0]["function"]["arguments"] = '{"path":3}'
    with pytest.raises(NativeError):
        _request(body(*messages, tools=[TOOL]), entry())


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
@pytest.mark.parametrize("target", ["https://example.invalid/schema", "file:///etc/passwd"])
def test_remote_schema_references_are_rejected_everywhere(keyword, target):
    schema = {"type": "object", "properties": {"nested": {keyword: target}}}
    with pytest.raises(NativeError):
        _schema(schema)
    tool = copy.deepcopy(TOOL)
    tool["function"]["parameters"] = schema
    with pytest.raises(NativeError):
        _request(body(tools=[tool]), entry())
    with pytest.raises(NativeError):
        _request(
            body(
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "answer", "schema": schema},
                }
            ),
            entry(),
        )


def test_local_schema_references_are_accepted_and_payload_retained():
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/s"}},
        "$defs": {"s": {"type": "string"}},
    }
    assert _schema(schema).is_valid({"x": "ok"})
    assert not _schema(schema).is_valid({"x": 1})
    request = body(
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema, "strict": True},
        }
    )
    assert _request(request, entry()) == request


@pytest.mark.parametrize("annotation", ["examples", "default", "const", "enum"])
def test_schema_literal_reference_names_and_instance_annotations_are_preserved(annotation):
    literal = {
        "$ref": "https://example.invalid/not-a-schema",
        "$id": {
            "$ref": "file:///etc/passwd",
            "$dynamicRef": "https://example.invalid/dynamic",
            "$recursiveRef": "https://example.invalid/recursive",
            "$id": "https://example.invalid/resource",
            "properties": {"nested": {"$ref": "https://example.invalid/also-data"}},
        },
    }
    schema = {
        "type": "object",
        "properties": {"$ref": {"type": "string"}, "$id": {"type": "object"}},
        annotation: [literal] if annotation in {"examples", "enum"} else literal,
    }
    assert _schema(schema).is_valid(literal)
    tool = copy.deepcopy(TOOL)
    tool["function"]["parameters"] = schema
    request = body(
        tools=[tool],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema},
        },
    )
    assert _request(request, entry()) == request


def test_local_reference_into_annotation_cannot_fetch_remote_schema(monkeypatch):
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("schema validation attempted external retrieval")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    schema = {
        "$ref": "#/default",
        "default": {"$ref": "https://example.invalid/private-schema"},
    }
    validator = _schema(schema)
    request = body(
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema},
        }
    )
    assert _request(request, entry()) == request
    with pytest.raises(NativeError) as caught:
        _validate(validator, {}, "Schema resolution failed")
    assert caught.value.status == 400


@pytest.mark.parametrize(
    "keyword",
    [
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
        "dependencies",
        "allOf",
        "anyOf",
        "oneOf",
        "prefixItems",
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
    ],
)
def test_external_references_nested_in_schema_keywords_are_rejected(keyword):
    remote = {"$ref": "https://example.invalid/schema"}
    if keyword in {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
        "dependencies",
    }:
        nested = {"nested": remote}
    elif keyword in {"allOf", "anyOf", "oneOf", "prefixItems"}:
        nested = [remote]
    else:
        nested = remote
    schema = {keyword: nested}
    with pytest.raises(NativeError) as caught:
        _schema(schema)
    assert caught.value.status == 400
    tool = copy.deepcopy(TOOL)
    tool["function"]["parameters"] = schema
    with pytest.raises(NativeError):
        _request(body(tools=[tool]), entry())
    with pytest.raises(NativeError):
        _request(
            body(
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "answer", "schema": schema},
                }
            ),
            entry(),
        )


def test_inline_images_remain_openai_content_parts():
    request = body(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}},
            ],
        }
    )
    assert _request(request, entry()) == request
    with pytest.raises(NativeError):
        _request(request, entry(capabilities={"input": ["text"], "output": ["text"]}))


@pytest.mark.parametrize(
    "image",
    [
        {"url": "http://127.0.0.1/private"},
        {"url": "file:///etc/passwd"},
        {"url": "data:image/png;base64,%%%"},
        {"url": "data:image/png;base64,aGk=", "detail": "high"},
    ],
)
def test_remote_or_invalid_images_are_rejected(image):
    with pytest.raises(NativeError):
        _request(body({"role": "user", "content": [{"type": "image_url", "image_url": image}]}), entry())


def test_model_without_tools_rejects_tool_declarations():
    with pytest.raises(NativeError):
        _request(body(tools=[TOOL]), entry(capabilities={"input": ["text"], "tools": False}))


@pytest.fixture
async def bridge(settings, native, monkeypatch):
    bridge = BunChatBridge(settings, native)
    monkeypatch.setattr(bridge, "start", AsyncMock())
    bridge._token = "private-worker-token"
    yield bridge
    await bridge.aclose()
    await native.aclose()


def transport(bridge, handler):
    bridge._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://localhost")


async def test_worker_transport_preserves_payload_and_uses_only_internal_auth(bridge):
    requests = []
    chunks = chat_chunks()

    def handle(request):
        requests.append(request)
        frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=frames)

    transport(bridge, handle)
    request = body(*history(), tools=[TOOL])
    turn = await bridge.open(request, SCOPE)
    bridge.start.assert_awaited_once()
    try:
        assert [chunk async for chunk in turn.events()] == chunks
    finally:
        await turn.aclose()
    assert len(requests) == 1
    sent = requests[0]
    assert sent.url.path == "/chat"
    assert sent.headers["authorization"] == f"Bearer {bridge._token}"
    assert sent.headers["x-zen-client-scope"] == SCOPE
    assert "local-test-key" not in str(sent.headers)
    assert json.loads(sent.content) == {**_request(request, entry()), "_zen_model_name": MODEL}
    assert not bridge._turns


@pytest.mark.parametrize("scope", ["", "A" * 64, "a" * 63, "g" * 64])
async def test_invalid_scope_never_starts_worker(bridge, scope):
    with pytest.raises(NativeError):
        await bridge.open(body(), scope)
    bridge.start.assert_not_awaited()


async def test_request_size_limit_precedes_worker_start(bridge):
    bridge.settings.max_request_bytes = 128
    with pytest.raises(NativeError):
        await bridge.open(body({"role": "user", "content": "x" * 256}), SCOPE)
    bridge.start.assert_not_awaited()


@pytest.mark.parametrize("model", ["paid", "unknown-free", "disabled", "absent", "jev-free"])
async def test_catalog_admission_precedes_worker_start(bridge, model):
    with pytest.raises(NativeError):
        await bridge.open({**body(), "model": model}, SCOPE)
    bridge.start.assert_not_awaited()


@pytest.mark.parametrize(
    "package",
    [None, "@opencode/ai/providers/openai/responses", "@opencode/ai/providers/unknown"],
)
async def test_unsupported_api_family_is_visible_but_never_starts_worker(bridge, package):
    bridge.client.server.rows[0]["package"] = package
    transport(bridge, lambda request: pytest.fail("unsupported API family reached the worker"))
    with pytest.raises(NativeError) as caught:
        await bridge.open(body(), SCOPE)
    assert caught.value.status == 400
    bridge.start.assert_not_awaited()
    assert not bridge._turns
    assert bridge.client.catalog.get(MODEL).package == package


async def test_worker_error_preserves_status_and_retry_after(bridge):
    transport(
        bridge,
        lambda request: httpx.Response(
            429,
            headers={"retry-after": "23"},
            json={
                "error": {
                    "type": "quota_error",
                    "message": f"quota exhausted: {bridge._token}",
                    "headers": {"authorization": "private-provider-token"},
                    "request": {"body": "private-provider-body"},
                }
            },
        ),
    )
    with pytest.raises(NativeError) as caught:
        turn = await bridge.open(body(), SCOPE)
        try:
            _ = [chunk async for chunk in turn.events()]
        finally:
            await turn.aclose()
    assert caught.value.payload == {
        "error": {
            "type": "quota_error",
            "message": "quota exhausted: [redacted]",
        }
    }
    assert caught.value.status == 429
    assert caught.value.retry_after == "23"
    assert not bridge._turns


async def test_truncated_worker_stream_is_not_successful(bridge):
    transport(
        bridge,
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(chat_chunks()[0])}\n\n",
        ),
    )
    turn = await bridge.open(body(), SCOPE)
    try:
        with pytest.raises(NativeError):
            _ = [chunk async for chunk in turn.events()]
    finally:
        await turn.aclose()
    assert not bridge._turns


async def test_abort_and_bridge_shutdown_close_unconsumed_turns(bridge):
    transport(bridge, lambda request: pytest.fail("unconsumed turn contacted worker"))
    client = bridge._client
    first = await bridge.open(body(), SCOPE)
    await first.abort()
    await first.aclose()
    assert not bridge._turns
    second = await bridge.open(body(), SCOPE)
    await bridge.aclose()
    await second.aclose()
    assert bridge._closed and not bridge._turns
    assert client.is_closed
    with pytest.raises(NativeError):
        await bridge.open(body(), SCOPE)


async def test_cancellation_closes_inflight_worker_response(bridge):
    entered = asyncio.Event()

    class WaitingStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            self.closed = True

    stream = WaitingStream()
    transport(
        bridge,
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        ),
    )
    turn = await bridge.open(body(), SCOPE)

    async def consume():
        return [chunk async for chunk in turn.events()]

    task = asyncio.create_task(consume())
    try:
        await entered.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed and not bridge._turns


async def test_cancellation_at_worker_response_handoff_closes_response(bridge):
    class UnconsumedStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            pytest.fail("cancelled response handoff started reading the body")
            yield b""

        async def aclose(self):
            self.closed = True

    stream = UnconsumedStream()
    response = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    def handle(request):
        # Queue cancellation before the completed send wakes its awaiting consumer.
        asyncio.get_running_loop().call_soon(consumer.cancel)
        return response

    transport(bridge, handle)
    turn = await bridge.open(body(), SCOPE)

    async def consume():
        return [chunk async for chunk in turn.events()]

    consumer = asyncio.create_task(consume())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, 1)
    assert response.is_closed and stream.closed
    assert not bridge._turns


async def test_worker_secrets_and_identity_are_private_per_bridge(settings, native):
    first = BunChatBridge(settings, native)
    second = BunChatBridge(settings, native)
    try:
        assert first._token != second._token
        assert first._identity_seed != second._identity_seed
        assert first._token not in settings.allowed_client_keys
        assert second._token not in settings.allowed_client_keys
        assert first._process is None and second._process is None
        assert first._client is None and second._client is None
    finally:
        await first.aclose()
        await second.aclose()
        await native.aclose()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/chat",
        "http://localhost/chat",
        "http://user:password@localhost:1234/chat",
        "http://localhost:1234/chat?token=secret",
    ],
)
def test_upstream_override_cannot_redirect_private_chat(settings, native, url):
    with pytest.raises(ValueError):
        BunChatBridge(settings, native, upstream_url=url)


@pytest.mark.parametrize("magic", [b'#!/bin/sh\nexec bun "$@"\n', b"text", b""])
async def test_start_rejects_noncompiled_bun(settings, native, tmp_path, monkeypatch, magic):
    binary = tmp_path / "bun"
    binary.write_bytes(magic)
    monkeypatch.setattr("zen_free_proxy.chat.shutil.which", lambda name: str(binary))
    spawn = AsyncMock(side_effect=AssertionError("noncompiled binary must not launch"))
    monkeypatch.setattr("zen_free_proxy.chat.asyncio.create_subprocess_exec", spawn)
    bridge = BunChatBridge(settings, native)
    try:
        with pytest.raises(NativeError) as caught:
            await bridge.start()
        assert caught.value.status == 503
        spawn.assert_not_awaited()
        assert bridge._temp is None and bridge._client is None
    finally:
        await bridge.aclose()


async def test_start_isolates_worker_files_environment_and_short_socket_path(
    settings,
    native,
    tmp_path,
    monkeypatch,
):
    binary = tmp_path / "bun"
    binary.write_bytes(b"\x7fELF")
    monkeypatch.setattr("zen_free_proxy.chat.shutil.which", lambda name: str(binary))
    ambient = tmp_path / ("long-ambient-temp-" * 10)
    ambient.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(ambient))
    monkeypatch.setenv("TMPDIR", str(ambient))
    for name in ("OPENAI_API_KEY", "OPENCODE_CONFIG", "ZEN_API_KEY", "HTTP_PROXY", "NODE_OPTIONS"):
        monkeypatch.setenv(name, "ambient-secret")
    process = SimpleNamespace(
        pid=123456,
        returncode=None,
        stdout=SimpleNamespace(
            readline=AsyncMock(return_value=b'{"ready":true}\n'),
            read=AsyncMock(return_value=b""),
        ),
        stderr=SimpleNamespace(read=AsyncMock(return_value=b"")),
        wait=AsyncMock(return_value=0),
        terminate=AsyncMock(),
        kill=AsyncMock(),
    )
    terminate = []
    monkeypatch.setattr("zen_free_proxy.chat.os.killpg", lambda pid, sig: terminate.append((pid, sig)))
    observed = {}

    async def spawn(*args, **kwargs):
        config_path = Path(args[2])
        root = config_path.parent
        observed.update(root=root, config_path=config_path, kwargs=kwargs, args=args)
        assert root.stat().st_mode & 0o777 == 0o700
        assert config_path.stat().st_mode & 0o777 == 0o600
        config = json.loads(config_path.read_text())
        observed["config"] = config
        assert len(config["socketPath"].encode()) < 108
        assert root.parent == Path("/tmp")
        assert set(config) == {
            "socketPath",
            "token",
            "upstreamUrl",
            "maxRequestBytes",
            "maxResponseBytes",
            "requestTimeoutMs",
            "framingPreamblePath",
            "framingToolsPath",
            "userAgent",
            "identitySeed",
        }
        env = kwargs["env"]
        assert set(env) == {
            "PATH",
            "LANG",
            "HOME",
            "TMPDIR",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "PWD",
        }
        for name in (
            "HOME",
            "TMPDIR",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "PWD",
        ):
            directory = Path(env[name])
            assert directory.parent == root
            assert directory.stat().st_mode & 0o777 == 0o700
        assert kwargs["cwd"] == env["PWD"]
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert "ambient-secret" not in json.dumps(config)
        assert "ambient-secret" not in json.dumps(env)
        assert "local-test-key" not in json.dumps(config)
        assert "local-test-key" not in json.dumps(env)
        return process

    spawn_mock = AsyncMock(side_effect=spawn)
    monkeypatch.setattr("zen_free_proxy.chat.asyncio.create_subprocess_exec", spawn_mock)
    bridge = BunChatBridge(settings, native)
    try:
        await bridge.start()
        await bridge.start()
        spawn_mock.assert_awaited_once()
        assert observed["args"][0] == str(binary)
        assert Path(observed["args"][1]).name == "chat_worker.mjs"
        assert observed["config"]["token"] == bridge._token
        assert observed["config"]["identitySeed"] == bridge._identity_seed
        assert bridge._client is not None
        client = bridge._client
    finally:
        await bridge.aclose()
    assert client.is_closed
    assert not observed["root"].exists()
    assert process.wait.await_count >= 1
    assert terminate == [(process.pid, signal.SIGTERM), (process.pid, signal.SIGKILL)]


async def test_tool_schema_failure_never_emits_successful_terminal_chunk(bridge):
    chunks = chat_chunks()
    chunks[0]["choices"][0]["delta"] = {
        "role": "assistant",
        "tool_calls": [
            {
                "index": 0,
                "id": "call_bad",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path":3}'},
            }
        ],
    }
    chunks[1]["choices"][0]["finish_reason"] = "tool_calls"
    frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    transport(
        bridge,
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=frames,
        ),
    )
    turn = await bridge.open(body(tools=[TOOL]), SCOPE)
    received = []
    try:
        with pytest.raises(NativeError) as caught:
            async for chunk in turn.events():
                received.append(chunk)
        assert caught.value.status == 502
        assert not any(choice["finish_reason"] for chunk in received for choice in chunk["choices"])
    finally:
        await turn.aclose()
    assert not bridge._turns


@pytest.mark.parametrize(
    "content,format_",
    [
        ("not JSON", {"type": "json_object"}),
        ("[]", {"type": "json_object"}),
        (
            '{"answer":3}',
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "answer",
                    "schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                        "required": ["answer"],
                    },
                },
            },
        ),
    ],
)
async def test_response_format_failure_never_emits_successful_terminal_chunk(bridge, content, format_):
    frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chat_chunks(content)) + "data: [DONE]\n\n"
    transport(
        bridge,
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=frames,
        ),
    )
    turn = await bridge.open(body(response_format=format_), SCOPE)
    received = []
    try:
        with pytest.raises(NativeError) as caught:
            async for chunk in turn.events():
                received.append(chunk)
        assert caught.value.status == 502
        assert not any(choice["finish_reason"] for chunk in received for choice in chunk["choices"])
    finally:
        await turn.aclose()
    assert not bridge._turns
