from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeChatTurn, chat_chunks
from zen_free_proxy.app import create_app
from zen_free_proxy.chat import BunChatBridge
from zen_free_proxy.config import Settings
from zen_free_proxy.native import NativeError

CHAT = {"model": "chat-free", "messages": [{"role": "user", "content": "hello"}]}
DECISION = {
    "model": "jev-free",
    "state": {"operation": "read"},
    "questions": {"safe": {"type": "bool", "instructions": "Is this safe?"}},
}


def test_native_catalog_price_gate_and_context(client):
    response = client.get("/v1/models")
    assert response.status_code == 200
    models = {row["id"]: row for row in response.json()["data"]}
    assert set(models) == {"chat-free", "jev-free"}
    assert models["chat-free"]["context_window"] == 1048576
    assert models["chat-free"]["max_output_tokens"] == 32768
    assert models["chat-free"]["modalities"] == ["text", "image"]
    assert client.get("/v1/models/opencode/chat-free").json()["id"] == "chat-free"


@pytest.mark.parametrize(
    "model", ["paid", "unknown-free", "cache-paid", "tier-paid", "disabled", "foreign", "absent"]
)
def test_unavailable_models_never_open_a_turn(client, chat, model):
    assert client.get(f"/v1/models/{model}").status_code == 404
    response = client.post("/v1/chat/completions", json={**CHAT, "model": model})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert not chat.turns


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/"),
        ("GET", "/healthz"),
        ("GET", "/v1/models"),
        ("GET", "/v1/models/chat-free"),
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/responses"),
        ("POST", "/v1/systemone"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/nonexistent"),
    ],
)
@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer wrong",
        "Basic local-test-key",
        "local-test-key",
        "Bearer ",
        "Bearer wrong, Bearer local-test-key",
    ],
)
def test_authentication_precedes_routes_and_body(client, native, chat, method, path, authorization):
    calls = len(native.server.calls)
    client.headers.pop("authorization", None)
    headers = {} if authorization is None else {"authorization": authorization}
    response = client.request(method, path, content=b"not-json", headers=headers)
    assert response.status_code == 401
    assert len(native.server.calls) == calls
    assert not chat.turns


def test_no_client_keys_prevents_startup():
    with pytest.raises(ValueError):
        create_app(Settings(_env_file=None, allowed_client_keys=[]))


def test_no_cors_permission(client):
    client.headers.pop("authorization")
    response = client.options(
        "/v1/chat/completions",
        headers={
            "origin": "https://untrusted.invalid",
            "access-control-request-method": "POST",
            "access-control-request-headers": "authorization,content-type",
        },
    )
    assert response.status_code == 401
    assert "access-control-allow-origin" not in response.headers
    response = client.get(
        "/v1/models",
        headers={"authorization": "Bearer local-test-key", "origin": "https://untrusted.invalid"},
    )
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", {"model": "chat-free", "input": "hello"}),
    ],
)
def test_chat_and_responses_collect_native_turn_and_close(client, chat, path, body):
    response = client.post(path, json=body)
    assert response.status_code == 200
    result = response.json()
    if path.endswith("responses"):
        assert result["output"][0]["content"][0]["text"] == "hello"
        assert result["usage"]["input_tokens"] == 3
    else:
        assert result["choices"][0]["message"]["content"] == "hello"
        assert result["choices"][0]["finish_reason"] == "stop"
        assert result["usage"]["total_tokens"] == 5
    assert chat.turns[0].closed and chat.turns[0].events_closed


def test_chat_stream_terminal_success_and_cleanup(client, chat):
    response = client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert response.status_code == 200
    frames = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    chunks = [json.loads(frame) for frame in frames[:-1]]
    assert chunks[0]["choices"][0]["delta"]["content"] == "hello"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chat.turns[0].closed


def test_systemone_uses_native_typed_decision(client, chat):
    response = client.post("/v1/systemone", json=DECISION)
    assert response.status_code == 200
    assert response.json()["answers"]["safe"]["noul"] == 0.75
    assert not chat.turns


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", {**CHAT, "model": "jev-free"}),
        ("/v1/responses", {"model": "jev-free", "input": "hello"}),
        ("/v1/systemone", {**DECISION, "model": "chat-free"}),
    ],
)
def test_model_kind_mismatch_is_bad_request(client, chat, path, body):
    assert client.post(path, json=body).status_code == 400
    assert not chat.turns


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses", "/v1/systemone"])
@pytest.mark.parametrize(
    "body",
    [
        b"{broken",
        b"[]",
        b"null",
        b"1",
        b'"text"',
        b'{"model":"chat-free","stream":1}',
        b'{"model":"chat-free","stream":"false"}',
        b'{"model":"chat-free","temperature":NaN}',
        b'{"model":"chat-free","temperature":1e999}',
        b'{"model":"chat-free","state":{"nested":[-1e999]}}',
        b'{"model":"chat-free","temperature":Infinity}',
        b"\xff",
    ],
)
def test_invalid_json_schema_is_400_before_native_io(client, native, chat, path, body):
    calls = len(native.server.calls)
    assert client.post(path, content=body, headers={"content-type": "application/json"}).status_code == 400
    assert len(native.server.calls) == calls
    assert not chat.turns


@pytest.mark.parametrize("model", [None, "", " ", 3, [], {}])
def test_model_requires_nonempty_string(client, chat, model):
    assert client.post("/v1/chat/completions", json={**CHAT, "model": model}).status_code == 400
    assert not chat.turns


def test_chunked_request_budget_is_enforced_before_native_io(client, settings, native, chat):
    settings.max_request_bytes = 16
    calls = len(native.server.calls)
    response = client.post("/v1/systemone", content=iter([b'{"state":"', b"x" * 20, b'"}']))
    assert response.status_code == 413
    assert len(native.server.calls) == calls
    assert not chat.turns


@pytest.mark.parametrize("stream", [False, True])
def test_response_budget_closes_turn_without_success(client, settings, chat, stream):
    settings.max_response_bytes = 64
    chat.factory = lambda: FakeChatTurn(chat_chunks("x" * 256))
    response = client.post("/v1/chat/completions", json={**CHAT, "stream": stream})
    assert response.status_code == 502
    if stream:
        assert "[DONE]" not in response.text
    assert chat.turns[0].closed and chat.turns[0].events_closed


@pytest.mark.parametrize("status", [400, 403, 429, 502, 504])
def test_native_error_preserves_status_and_retry_after(client, chat, status):
    chat.error = NativeError(status, {"error": {"message": "quota exhausted", "type": "quota_error"}}, "37")
    response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == status
    assert response.json()["error"]["type"] == "quota_error"
    if status == 429:
        assert response.headers["retry-after"] == "37"
    else:
        assert "retry-after" not in response.headers


def test_partial_native_failure_never_claims_stream_success(client, chat):
    chat.factory = lambda: FakeChatTurn(
        chat_chunks()[:1],
        error=NativeError(429, {"error": {"message": "quota exhausted", "type": "quota_error"}}),
    )
    response = client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert "hello" in response.text and "quota_error" in response.text
    assert "[DONE]" not in response.text
    assert chat.turns[0].closed and chat.turns[0].events_closed


def test_health_degrades_on_native_failure(client, native):
    native.server.error = NativeError(502, {"error": {"message": "unavailable"}})
    assert client.get("/healthz").status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_deadline_cleans_turn_and_releases_admission(settings, native, chat, stream):
    settings.request_timeout = 0.02
    settings.max_concurrent_requests = 1
    await native.refresh_catalog(0)
    chat.factory = lambda: FakeChatTurn(gate=asyncio.Event())
    app = create_app(settings, native, chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"authorization": "Bearer local-test-key"},
    ) as client:
        response = await client.post("/v1/chat/completions", json={**CHAT, "stream": stream})
        assert response.status_code == 504
        if stream:
            assert "[DONE]" not in response.text
        assert chat.turns[0].closed and chat.turns[0].events_closed
        assert (await client.get("/v1/models")).status_code == 200
    await native.aclose()


@pytest.mark.asyncio
async def test_admission_holds_slot_until_stream_closes(settings, native, chat):
    settings.max_concurrent_requests = 1
    await native.refresh_catalog(0)
    entered, release = asyncio.Event(), asyncio.Event()
    chat.factory = lambda: FakeChatTurn(gate=release, entered=entered)
    app = create_app(settings, native, chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"authorization": "Bearer local-test-key"},
    ) as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", json={**CHAT, "stream": True}))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            busy = await client.get("/v1/models")
            assert busy.status_code == 503
            assert busy.headers["retry-after"] == "1"
        finally:
            release.set()
            await first
        assert chat.turns[0].closed
        assert (await client.get("/v1/models")).status_code == 200
    await native.aclose()


def test_lifespan_closes_controlled_backends(settings, native, chat):
    with TestClient(create_app(settings, native, chat)):
        assert not native.server.closed
    assert native.server.closed and chat.closed


def test_decision_quota_preserves_retry_after(client, native):
    native.server.error = NativeError(
        429, {"error": {"message": "quota exhausted", "type": "quota_error"}}, "19"
    )
    response = client.post("/v1/systemone", json=DECISION)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "19"
    assert response.json()["error"]["type"] == "quota_error"


@pytest.mark.asyncio
async def test_systemone_projects_native_provider_rejection(settings, native, chat, monkeypatch):
    from tests.test_native import backend

    server = backend(
        lambda request: httpx.Response(
            502,
            json={
                "_tag": "ProviderRequestError",
                "providerID": "opencode",
                "status": 429,
                "reason": "rate_limit",
                "message": "Provider rejected account-test-secret",
                "retryAfterMs": 1501,
            },
        )
    )
    monkeypatch.setattr(native.server, "post_json", server.post_json)
    try:
        await native.refresh_catalog(0)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(settings, native, chat)),
            base_url="http://local",
            headers={"authorization": "Bearer local-test-key"},
        ) as consumer:
            response = await consumer.post("/v1/systemone", json=DECISION)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "2"
        assert response.json() == {
            "error": {
                "message": "Provider rejected [redacted]",
                "type": "ProviderRequestError",
                "param": None,
                "code": "rate_limit",
            }
        }
    finally:
        await server.aclose()
        await native.aclose()


@pytest.mark.parametrize(
    "fields,code",
    [
        ({"reason": reason}, reason)
        for reason in (
            "authentication",
            "rate_limit",
            "content_filter",
            "invalid_request",
            "overloaded",
            "provider",
        )
    ]
    + [
        ({"reason": "unknown"}, None),
        ({"reason": ["rate_limit"]}, None),
        ({"reason": "rate_limit", "_tag": "OtherError"}, None),
        ({"reason": "rate_limit", "code": "explicit_code"}, "explicit_code"),
    ],
)
def test_provider_reason_projection_requires_declared_enum_and_preserves_code(client, chat, fields, code):
    chat.error = NativeError(
        502,
        {"_tag": "ProviderRequestError", "message": "Provider rejected request", **fields},
    )
    response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", {"model": "chat-free", "input": "hello"}),
    ],
)
def test_session_error_private_details_never_enter_public_json(client, chat, path, body):
    chat.error = NativeError(
        429,
        {
            "error": {
                "type": "provider.rate_limit",
                "message": "Provider rejected request",
                "status": 429,
                "retryAfterMs": 1501,
                "response": {"body": "private-vendor-body"},
                "headers": {"authorization": "private-header"},
                "cookies": "private-cookie",
                "request": {"body": "private-request-body"},
                "opaque": "private-extra",
            }
        },
        "2",
    )
    response = client.post(path, json=body)
    assert response.status_code == 429
    assert response.json() == {
        "error": {
            "message": "Provider rejected request",
            "type": "provider.rate_limit",
            "param": None,
            "code": None,
        }
    }
    assert "private-" not in response.text
    assert not any("private-" in value for value in response.headers.values())


@pytest.mark.asyncio
async def test_cancelled_request_closes_turn_and_releases_slot(settings, native, chat):
    settings.max_concurrent_requests = 1
    await native.refresh_catalog(0)
    entered = asyncio.Event()
    chat.factory = lambda: FakeChatTurn(gate=asyncio.Event(), entered=entered)
    app = create_app(settings, native, chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"authorization": "Bearer local-test-key"},
    ) as client:
        pending = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
        try:
            await asyncio.wait_for(entered.wait(), 1)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert chat.turns[0].closed and chat.turns[0].events_closed
        assert (await client.get("/v1/models")).status_code == 200
    await native.aclose()


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", {"model": "chat-free", "input": "hello"}),
    ],
)
@pytest.mark.parametrize("role_first", [False, True])
def test_quota_before_meaningful_output_remains_http_429(client, chat, path, body, role_first):
    role = chat_chunks()[0]
    role["choices"][0]["delta"] = {"role": "assistant"}
    chat.factory = lambda: FakeChatTurn(
        [role] if role_first else [],
        error=NativeError(429, {"error": {"type": "quota_error", "message": "quota exhausted"}}, "23"),
    )
    response = client.post(path, json={**body, "stream": True})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "23"
    assert response.json()["error"]["type"] == "quota_error"
    assert chat.turns[0].closed and chat.turns[0].events_closed


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", {"model": "chat-free", "input": "hello"}),
    ],
)
def test_quota_after_meaningful_output_is_sse_error(client, chat, path, body):
    chat.factory = lambda: FakeChatTurn(
        chat_chunks()[:1],
        error=NativeError(
            429,
            {
                "error": {
                    "type": "quota_error",
                    "message": "quota exhausted",
                    "status": 429,
                    "retryAfterMs": 23000,
                    "response": {"body": "private-vendor-body"},
                    "headers": {"authorization": "private-header"},
                    "cookies": "private-cookie",
                    "request": {"body": "private-request-body"},
                    "opaque": "private-extra",
                }
            },
            "23",
        ),
    )
    response = client.post(path, json={**body, "stream": True})
    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]
    assert "hello" in response.text and "quota_error" in response.text
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    error = frames[-1] if path.endswith("responses") else frames[-1]["error"]
    assert error == {"message": "quota exhausted", "type": "quota_error", "param": None, "code": None}
    assert "private-" not in response.text
    assert not any("private-" in value for value in response.headers.values())
    assert "[DONE]" not in response.text
    assert "event: response.completed" not in response.text
    assert chat.turns[0].closed and chat.turns[0].events_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["headers", "wire_budget"])
async def test_http_delivery_failure_closes_chat_turn(settings, native, chat, failure):
    chat.factory = FakeChatTurn
    app = create_app(settings, native, chat)
    payload = {"model": "chat-free", "input": "hello", "stream": True}
    try:
        if failure == "headers":
            raw = json.dumps(payload).encode()
            sent_body = False

            async def receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                await asyncio.Event().wait()

            async def send(message):
                if message["type"] == "http.response.start":
                    raise RuntimeError("client disconnected before response body")

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/v1/responses",
                "raw_path": b"/v1/responses",
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"authorization", b"Bearer local-test-key"),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 1234),
                "server": ("127.0.0.1", 80),
            }
            with pytest.raises(RuntimeError, match="client disconnected"):
                await app(scope, receive, send)
        else:
            settings.max_response_bytes = 1000
            payload["metadata"] = {"note": "x" * 800}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://local",
                headers={"authorization": "Bearer local-test-key"},
            ) as client:
                response = await client.post("/v1/responses", json=payload)
            assert response.status_code == 200
            assert "event: error" in response.text
            assert "event: response.completed" not in response.text
        assert len(chat.turns) == 1
        assert chat.turns[0].closed and chat.turns[0].events_closed
    finally:
        await native.aclose()


def _chat_scope():
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", b"Bearer local-test-key"),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }


@pytest.fixture
async def real_chat(settings, native, monkeypatch):
    relay = BunChatBridge(settings, native)
    monkeypatch.setattr(relay, "start", AsyncMock())
    yield relay
    await relay.aclose()
    await native.aclose()


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", {"model": "chat-free", "input": "hello"}),
    ],
)
async def test_native_responses_family_is_listed_but_rejected_before_chat_start(
    settings, native, real_chat, path, body
):
    native.server.rows[0]["package"] = "@opencode/ai/providers/openai/responses"
    app = create_app(settings, native, real_chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
        headers={"authorization": "Bearer local-test-key"},
    ) as client:
        models = (await client.get("/v1/models")).json()["data"]
        assert any(model["id"] == "chat-free" for model in models)
        response = await client.post(path, json=body)
    assert response.status_code == 400
    real_chat.start.assert_not_awaited()
    assert not real_chat._turns


@pytest.mark.asyncio
async def test_real_chat_probe_transfers_to_asgi23_body_before_upstream_error(settings, native, real_chat):
    settings.max_concurrent_requests = 1
    content_sent = asyncio.Event()

    class ErrorAfterContent(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield f"data: {json.dumps(chat_chunks()[0])}\n\n".encode()
            await content_sent.wait()
            yield b'data: {"error":{"type":"quota_error","message":"quota exhausted","status":429}}\n\n'

        async def aclose(self):
            self.closed = True

    upstream = ErrorAfterContent()
    real_chat._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=upstream
            )
        ),
        base_url="http://localhost",
    )
    app = create_app(settings, native, real_chat)
    body_sent = False
    messages = []

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {
                "type": "http.request",
                "body": json.dumps({**CHAT, "stream": True}).encode(),
                "more_body": False,
            }
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)
        if b"hello" in message.get("body", b""):
            content_sent.set()

    await asyncio.wait_for(app(_chat_scope(), receive, send), 1)
    assert messages[0]["type"] == "http.response.start"
    assert messages[0]["status"] == 200
    wire = b"".join(message.get("body", b"") for message in messages)
    assert b"hello" in wire and b"quota_error" in wire
    assert b"[DONE]" not in wire
    assert messages[-1]["type"] == "http.response.body"
    assert not messages[-1].get("more_body", False)
    assert upstream.closed
    assert not real_chat._turns
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        assert (
            await client.get("/v1/models", headers={"authorization": "Bearer local-test-key"})
        ).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("upstream_phase", ["pending_send", "silent_body"])
async def test_real_chat_disconnect_after_request_body_releases_silent_upstream(
    settings, native, real_chat, stream, upstream_phase
):
    settings.max_concurrent_requests = 1
    entered, cleaned = asyncio.Event(), asyncio.Event()

    class SilentStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            cleaned.set()

    async def handle(request):
        if upstream_phase == "pending_send":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SilentStream())

    real_chat._client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://localhost")
    app = create_app(settings, native, real_chat)
    body_sent = False
    messages = []

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {
                "type": "http.request",
                "body": json.dumps({**CHAT, "stream": stream}).encode(),
                "more_body": False,
            }
        await entered.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    result = await asyncio.wait_for(
        asyncio.gather(app(_chat_scope(), receive, send), return_exceptions=True), 1
    )
    assert isinstance(result[0], asyncio.CancelledError)
    assert entered.is_set() and cleaned.is_set()
    assert not messages
    assert not real_chat._turns
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        assert (
            await client.get("/v1/models", headers={"authorization": "Bearer local-test-key"})
        ).status_code == 200
