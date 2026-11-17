from __future__ import annotations

import asyncio
import os
from copy import deepcopy

import httpx
import pytest
from fastapi.testclient import TestClient

from zen_free_proxy import keyring
from zen_free_proxy.app import create_app
from zen_free_proxy.config import Settings, get_settings
from zen_free_proxy.upstream import OpenCodeClient


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    for name in tuple(os.environ):
        if name.startswith("ZEN_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    def forbidden(*args, **kwargs):
        pytest.fail("test attempted an uncontrolled subprocess, network request, or keyring lookup")

    async def forbidden_async(*args, **kwargs):
        forbidden()

    async_request = httpx.AsyncHTTPTransport.handle_async_request
    sync_request = httpx.HTTPTransport.handle_request

    async def local_async_request(transport, request):
        if request.url.host not in ("127.0.0.1", "::1", "localhost"):
            forbidden()
        return await async_request(transport, request)

    def local_request(transport, request):
        if request.url.host not in ("127.0.0.1", "::1", "localhost"):
            forbidden()
        return sync_request(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_async_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", local_request)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_async)
    monkeypatch.setattr(keyring.subprocess, "run", forbidden)
    yield
    get_settings.cache_clear()


def native_model(id="chat-free", **overrides):
    return {
        "id": id,
        "providerID": "opencode",
        "type": "chat",
        "package": "@opencode/ai/providers/openai-compatible",
        "enabled": True,
        "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
        "limit": {"context": 1048576, "output": 32768},
        "capabilities": {"input": ["text", "image"], "output": ["text"]},
        **overrides,
    }


CATALOG_ROWS = [
    native_model(),
    native_model("jev-free", type="decision"),
    native_model("paid", cost=[{"input": 1, "output": 0, "cache": {"read": 0, "write": 0}}]),
    native_model("unknown-free", cost=[]),
    native_model("cache-paid", cost=[{"input": 0, "output": 0, "cache": {"read": 1, "write": 0}}]),
    native_model(
        "tier-paid",
        cost=[
            {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
            {
                "tier": {"type": "context", "size": 100},
                "input": 1,
                "output": 0,
                "cache": {"read": 0, "write": 0},
            },
        ],
    ),
    native_model("disabled", enabled=False),
    native_model("foreign", providerID="other"),
]


class ControlledServer:
    def __init__(self, settings, *, config=None):
        self.rows = deepcopy(CATALOG_ROWS)
        self.closed = False
        self.calls = []
        self.error = None

    async def start(self):
        pass

    async def aclose(self):
        self.closed = True

    async def get_json(self, path, params=None):
        self.calls.append((path, params))
        if self.error:
            raise self.error
        if path == "/api/info":
            return {"version": "controlled"}
        assert path == "/api/model"
        return {"data": [row for row in self.rows if row["type"] == params["types"]]}

    async def post_json(self, path, body):
        self.calls.append((path, body))
        if self.error:
            raise self.error
        assert path == "/api/experimental/generate/decisions"
        return {"data": {"answers": [{"name": "safe", "type": "predicate", "probability": 0.75}]}}


def chat_chunks(text="hello"):
    base = {
        "id": "chatcmpl-controlled",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "chat-free",
    }
    return [
        {
            **base,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
        },
        {
            **base,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        },
    ]


class FakeChatTurn:
    def __init__(self, chunks=None, *, gate=None, entered=None, error=None):
        self.chunks = chat_chunks() if chunks is None else chunks
        self.gate, self.entered, self.error = gate, entered, error
        self.closed = False
        self.events_closed = False

    async def events(self):
        try:
            if self.entered:
                self.entered.set()
            if self.gate:
                await self.gate.wait()
            for chunk in self.chunks:
                yield chunk
            if self.error:
                raise self.error
        finally:
            self.events_closed = True

    async def aclose(self):
        self.closed = True

    async def abort(self):
        await self.aclose()


class ControlledChat:
    def __init__(self):
        self.turns = []
        self.error = None
        self.factory = FakeChatTurn
        self.closed = False

    async def open(self, body, client_scope):
        if self.error:
            raise self.error
        turn = self.factory()
        self.turns.append(turn)
        return turn

    async def aclose(self):
        self.closed = True
        for turn in self.turns:
            await turn.aclose()


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        allowed_client_keys=["local-test-key"],
        catalog_ttl=0,
        request_timeout=5,
        connect_timeout=5,
    )


@pytest.fixture
def native(settings):
    return OpenCodeClient(settings, server_factory=ControlledServer)


@pytest.fixture
def chat():
    return ControlledChat()


@pytest.fixture
def client(settings, native, chat):
    with TestClient(
        create_app(settings, native, chat), headers={"authorization": "Bearer local-test-key"}
    ) as client:
        yield client
