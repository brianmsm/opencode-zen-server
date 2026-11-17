"""Authenticated OpenAI/SystemOne surface over private native OpenCode backends."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import bridge
from .catalog import CatalogEntry, normalize_model_id
from .chat import BunChatBridge, ChatTurn
from .config import Settings, get_settings
from .native import NativeError, decode_json
from .sse import SSE_DONE, openai_error, sse_json
from .upstream import OpenCodeClient

log = logging.getLogger("zen_free_proxy")
TITLE = "Zen Free Proxy"
APP_FACTORY = "zen_free_proxy.app:create_app"


class _AdmissionMiddleware:
    def __init__(self, app: ASGIApp, keys: list[str], limit: int, timeout: float) -> None:
        self.app = app
        self.keys = [key.encode("utf-8") for key in keys]
        self.slots = asyncio.Semaphore(limit)
        self.timeout = timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        authorization = Request(scope).headers.get("authorization", "")
        presented = authorization.removeprefix("Bearer ").encode("utf-8")
        if not authorization.startswith("Bearer ") or not any(
            hmac.compare_digest(presented, key) for key in self.keys
        ):
            await JSONResponse(
                status_code=401,
                content=openai_error(
                    "unknown client api key", type_="authentication_error", code="invalid_api_key"
                ),
            )(scope, receive, send)
            return
        if self.slots.locked():
            await JSONResponse(
                status_code=503,
                content=openai_error("proxy concurrency limit reached", code="server_busy"),
                headers={"retry-after": "1"},
            )(scope, receive, send)
            return
        await self.slots.acquire()
        scope.setdefault("state", {})["client_scope"] = hashlib.sha256(presented).hexdigest()
        started = False
        streaming = False

        async def tracked_send(message):
            nonlocal started, streaming
            if message["type"] == "http.response.start":
                started = True
                streaming = any(
                    key.lower() == b"content-type" and b"text/event-stream" in value
                    for key, value in message.get("headers", [])
                )
            await send(message)

        try:
            async with asyncio.timeout(self.timeout):
                await self.app(scope, receive, tracked_send)
        except TimeoutError:
            turn = scope.get("state", {}).get("chat_turn")
            if turn is not None:
                await turn.abort()
            error = openai_error("proxy request deadline exceeded", type_="upstream_error")
            if not started:
                await JSONResponse(status_code=504, content=error)(scope, receive, send)
            else:
                body = sse_json(error).encode() if streaming else b""
                await send({"type": "http.response.body", "body": body, "more_body": False})
        except BaseException:
            turn = scope.get("state", {}).get("chat_turn")
            if turn is not None:
                await turn.abort()
            raise
        finally:
            try:
                turn = scope.get("state", {}).get("chat_turn")
                if turn is not None:
                    await turn.aclose()
            finally:
                self.slots.release()


def create_app(
    settings: Settings | None = None,
    client: OpenCodeClient | None = None,
    chat: BunChatBridge | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    if not settings.auth_required:
        raise ValueError("configure at least one non-empty allowed client key")
    native = client or OpenCodeClient(settings)
    relay = chat or BunChatBridge(settings, native)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log.info("native OpenCode bridge on %s:%d (client auth required)", settings.host, settings.port)
        try:
            await native.refresh_catalog(settings.catalog_ttl)
            yield
        finally:
            try:
                await relay.aclose()
            finally:
                await native.aclose()

    app = FastAPI(title=TITLE, version="0.1.2", lifespan=lifespan)
    app.add_middleware(
        _AdmissionMiddleware,
        keys=settings.allowed_client_keys,
        limit=settings.max_concurrent_requests,
        timeout=settings.request_timeout,
    )
    app.state.settings = settings
    app.state.native = native
    app.state.chat = relay

    @app.exception_handler(NativeError)
    async def native_failure(_: Request, exc: NativeError) -> JSONResponse:
        return _error_response(exc)

    @app.exception_handler(_BadRequest)
    async def bad_request(_: Request, exc: _BadRequest) -> JSONResponse:
        return JSONResponse(status_code=400, content=openai_error(str(exc)))

    @app.exception_handler(_PayloadTooLarge)
    async def payload_limit(_: Request, exc: _PayloadTooLarge) -> JSONResponse:
        return JSONResponse(status_code=413, content=openai_error("request body exceeds configured limit"))

    @app.exception_handler(ValueError)
    async def invalid_payload(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content=openai_error(str(exc)))

    @app.get("/")
    async def root() -> dict[str, Any]:
        return {
            "service": TITLE,
            "transport": "native-opencode",
            "upstream_credential_configured": bool(settings.api_key or settings.opencode_data_home),
            "client_auth_required": True,
            "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/responses", "/v1/systemone", "/healthz"],
            "free_models": native.catalog.ids(),
        }

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            info = await native.server.get_json("/api/info")
        except NativeError:
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "detail": "OpenCode unavailable"},
            )
        return JSONResponse(
            content={
                "status": "ok",
                "opencode_version": info.get("version"),
                "free_models": len(native.catalog),
            }
        )

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        await native.refresh_catalog(settings.catalog_ttl)
        return {"object": "list", "data": [entry.to_openai() for entry in native.catalog]}

    @app.get("/v1/models/{model_id:path}")
    async def retrieve_model(model_id: str) -> JSONResponse:
        await native.refresh_catalog(settings.catalog_ttl)
        return JSONResponse(_model(native, model_id).to_openai())

    async def chat_response(request: Request, *, responses: bool = False) -> Response:
        original = await _json_body(request)

        async def prepare() -> Response:
            await native.refresh_catalog(settings.catalog_ttl)
            body = bridge.responses_request_to_chat(original) if responses else original
            entry = _model(native, body.get("model"))
            if entry.kind != "chat":
                raise _BadRequest(f"{entry.id} is a decision model; call POST /v1/systemone")
            body["model"] = entry.id
            turn = await relay.open(body, request.state.client_scope)
            request.state.chat_turn = turn
            if body.get("stream", False):
                return await _stream_response(
                    turn, settings.max_response_bytes, original if responses else None
                )
            try:
                completion = await bridge.collect_chat(_bounded_chunks(turn, settings.max_response_bytes))
                payload = (
                    bridge.chat_completion_to_response(completion, original) if responses else completion
                )
                return _limited_json(payload, settings.max_response_bytes)
            except BaseException:
                await turn.abort()
                raise
            finally:
                await turn.aclose()

        async def disconnected() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                await asyncio.sleep(0)

        # The body is consumed; relinquish receive before StreamingResponse owns it.
        operation = asyncio.create_task(prepare())
        monitor = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({operation, monitor}, return_when=asyncio.FIRST_COMPLETED)
            if operation in done:
                return operation.result()
            raise asyncio.CancelledError()
        finally:
            monitor.cancel()
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, monitor, return_exceptions=True)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        return await chat_response(request)

    @app.post("/v1/responses")
    async def responses(request: Request) -> Response:
        return await chat_response(request, responses=True)

    @app.post("/v1/systemone")
    async def systemone(request: Request) -> JSONResponse:
        body = await _json_body(request)
        await native.refresh_catalog(settings.catalog_ttl)
        entry = _model(native, body.get("model"))
        if entry.kind != "decision":
            raise _BadRequest(f"{entry.id} is a chat model; call POST /v1/chat/completions")
        body["model"] = entry.id
        return _limited_json(await native.systemone(body), settings.max_response_bytes)

    return app


def _limited_json(payload: dict[str, Any], limit: int) -> JSONResponse:
    try:
        response = JSONResponse(payload)
    except (TypeError, ValueError):
        raise NativeError(502, openai_error("invalid OpenCode output", type_="upstream_error")) from None
    if len(response.body) > limit:
        raise NativeError(502, openai_error("response exceeds configured byte limit", type_="upstream_error"))
    return response


async def _bounded_chunks(turn: ChatTurn, limit: int) -> AsyncIterator[dict[str, Any]]:
    size = 0
    async with aclosing(turn.events()) as events:
        async for chunk in events:
            try:
                size += len(json.dumps(chunk, allow_nan=False).encode("utf-8"))
            except (TypeError, ValueError):
                raise NativeError(
                    502, openai_error("invalid OpenCode output", type_="upstream_error")
                ) from None
            if size > limit:
                raise NativeError(
                    502, openai_error("response exceeds configured byte limit", type_="upstream_error")
                )
            yield chunk


class _ChatStreamingResponse(StreamingResponse):
    def __init__(self, content, *, source, turn, **kwargs):
        super().__init__(content, **kwargs)
        self.source = source
        self.turn = turn

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Header delivery can fail before the response iterator is ever started.
            try:
                await self.body_iterator.aclose()
            finally:
                try:
                    await self.source.aclose()
                finally:
                    await self.turn.aclose()


async def _stream_response(turn: ChatTurn, limit: int, responses: dict[str, Any] | None) -> StreamingResponse:
    source = _bounded_chunks(turn, limit)
    pending = []
    probe = bridge.ChatAccumulator()
    try:
        while True:
            chunk = await anext(source)
            probe.add(chunk)
            pending.append(chunk)
            if any(
                choice.get("finish_reason") is not None
                or any(
                    choice["delta"].get(key)
                    for key in ("content", "reasoning_content", "refusal", "tool_calls")
                )
                for choice in chunk["choices"]
            ):
                break
    except StopAsyncIteration:
        await source.aclose()
        await turn.abort()
        raise NativeError(502, openai_error("OpenCode stream ended before completion")) from None
    except BaseException:
        await source.aclose()
        await turn.abort()
        raise

    async def prepared() -> AsyncIterator[dict[str, Any]]:
        try:
            for chunk in pending:
                yield chunk
            async for chunk in source:
                yield chunk
        finally:
            await source.aclose()

    async def stream() -> AsyncIterator[str]:
        chunks = prepared()
        size = 0

        def bounded_frame(frame: str) -> str:
            nonlocal size
            size += len(frame.encode("utf-8"))
            if size > limit:
                raise NativeError(
                    502, openai_error("response exceeds configured byte limit", type_="upstream_error")
                )
            return frame

        try:
            if responses is not None:
                async with aclosing(bridge.chat_sse_to_responses(chunks, responses)) as frames:
                    async for frame in frames:
                        yield bounded_frame(frame)
            else:
                accumulator = bridge.ChatAccumulator()
                async with aclosing(chunks):
                    async for chunk in chunks:
                        accumulator.add(chunk)
                        yield bounded_frame(sse_json(chunk))
                accumulator.completion()
                yield bounded_frame(SSE_DONE)
        except NativeError as exc:
            await turn.abort()
            error = _error_payload(exc)
            if responses is not None:
                yield sse_json({"type": "error", **error["error"]}, event="error")
            else:
                yield sse_json(error)
        except (ValueError, TypeError):
            await turn.abort()
            error = openai_error("invalid or interrupted OpenCode output", type_="upstream_error")
            if responses is not None:
                yield sse_json({"type": "error", **error["error"]}, event="error")
            else:
                yield sse_json(error)
        except BaseException:
            await turn.abort()
            raise
        finally:
            await turn.aclose()

    return _ChatStreamingResponse(
        stream(),
        source=source,
        turn=turn,
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
    )


def _error_payload(exc: NativeError) -> dict[str, Any]:
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
    code = error.get("code")
    if code is None and error.get("_tag") == "ProviderRequestError":
        reason = error.get("reason")
        if reason in (
            "authentication",
            "rate_limit",
            "content_filter",
            "invalid_request",
            "overloaded",
            "provider",
        ):
            code = reason
    return openai_error(
        str(error.get("message") or "OpenCode request failed"),
        type_=str(error.get("type") or error.get("_tag") or "upstream_error"),
        code=code,
    )


def _error_response(exc: NativeError) -> JSONResponse:
    headers = {"retry-after": exc.retry_after} if exc.status == 429 and exc.retry_after else None
    return JSONResponse(
        status_code=exc.status if 400 <= exc.status < 600 else 502,
        content=_error_payload(exc),
        headers=headers,
    )


def _model(native: OpenCodeClient, model_id: Any) -> CatalogEntry:
    if not isinstance(model_id, str) or not model_id.strip():
        raise _BadRequest("'model' must be a non-empty string")
    name = normalize_model_id(model_id)
    entry = native.catalog.get(name)
    if entry is None:
        detail = "is not explicitly priced free" if native.catalog.is_blocked(name) else "is unavailable"
        raise NativeError(404, openai_error(f"{name} {detail}", code="model_not_found"))
    return entry


async def _json_body(request: Request) -> dict[str, Any]:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > request.app.state.settings.max_request_bytes:
            raise _PayloadTooLarge
        raw.extend(chunk)
    try:
        body = decode_json(raw)
    except ValueError as exc:
        raise _BadRequest("invalid JSON body") from exc
    if not isinstance(body, dict):
        raise _BadRequest("request body must be a JSON object")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise _BadRequest("'stream' must be a boolean")
    return body


class _BadRequest(Exception):
    """Invalid caller input, before model generation."""


class _PayloadTooLarge(Exception):
    """The caller exceeded the request-body budget."""
