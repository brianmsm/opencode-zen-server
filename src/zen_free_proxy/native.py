"""Owned, authenticated OpenCode processes; no user's profile is inherited."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import secrets
import shutil
import signal
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from .config import Settings


class NativeError(Exception):
    def __init__(self, status: int, payload: dict, retry_after: str | None = None) -> None:
        self.status = status
        self.payload = payload
        self.retry_after = retry_after
        super().__init__(f"Native OpenCode request failed ({status})")

    @property
    def message(self) -> str:
        error = self.payload.get("error", self.payload)
        return (
            str(error.get("message", "Native OpenCode request failed."))
            if isinstance(error, dict)
            else "Native OpenCode request failed."
        )


def failure(status: int, message: str) -> NativeError:
    return NativeError(status, {"error": {"message": message, "type": "native_error"}})


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def decode_json(raw: bytes | str) -> Any:
    """Decode finite JSON, reporting invalid or excessive nesting as ValueError."""
    try:
        return json.loads(raw, parse_float=_finite_float, parse_constant=_finite_float)
    except RecursionError:
        raise ValueError("JSON nesting exceeds the parser limit") from None


def _merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        result[key] = (
            _merge(result[key], value)
            if isinstance(value, dict) and isinstance(result.get(key), dict)
            else copy.deepcopy(value)
        )
    return result


class NativeServer:
    def __init__(
        self,
        settings: Settings,
        *,
        config: dict | None = None,
    ) -> None:
        self.settings = settings
        self._config = config or {}
        self._password = secrets.token_urlsafe(32)
        self._secrets = [v for v in (settings.api_key, self._password) if v]
        self._temp: tempfile.TemporaryDirectory | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._drains: list[asyncio.Task] = []
        self._client: httpx.AsyncClient | None = None
        self.base_url = ""
        self._lock = asyncio.Lock()

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "[redacted]")
            return re.sub(r"(https?://)[^/\s]+@", r"\1[redacted]@", value)
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        return value

    async def start(self) -> None:
        async with self._lock:
            if self._client is not None:
                return
            try:
                async with asyncio.timeout(self.settings.connect_timeout):
                    await self._start()
            except BaseException as exc:
                await self.aclose()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if isinstance(exc, NativeError):
                    raise
                raise failure(502, "Could not start the private native OpenCode backend.") from None

    async def _start(self) -> None:
        binary = shutil.which(self.settings.opencode_binary)
        if binary is None:
            raise failure(503, "The native OpenCode executable is unavailable.")
        try:
            with open(binary, "rb") as executable:
                magic = executable.read(4)
        except OSError:
            raise failure(503, "Cannot read the configured native OpenCode executable.") from None
        native_magic = {
            b"\x7fELF",
            b"\xfe\xed\xfa\xce",
            b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf",
            b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca",
            b"\xca\xfe\xba\xbf",
            b"\xbf\xba\xfe\xca",
        }
        if magic not in native_magic and not magic.startswith(b"MZ"):
            raise failure(
                503,
                "Configure opencode_binary (--opencode-binary) to the real compiled OpenCode "
                "executable, not a shell, mise or npm launcher. Automatic installation is not allowed.",
            )
        self._temp = tempfile.TemporaryDirectory(prefix="zen-native-")
        root = Path(self._temp.name)
        environment = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "OPENCODE_PASSWORD": self._password,
        }
        environment["OPENCODE_CONFIG_PROJECT_DISABLE"] = "1"
        for name in ("CONFIG", "DATA", "CACHE", "STATE"):
            environment[f"XDG_{name}_HOME"] = str(root / name.lower())
        for value in (
            environment["HOME"],
            environment["TMPDIR"],
            *(environment[f"XDG_{n}_HOME"] for n in ("CONFIG", "DATA", "CACHE", "STATE")),
        ):
            Path(value).mkdir(mode=0o700)
        data_home = self.settings.opencode_data_home
        if data_home is not None:
            if not data_home.is_absolute() or not data_home.is_dir():
                raise failure(503, "The native OAuth data home must be an existing absolute directory.")
            environment["XDG_DATA_HOME"] = str(data_home)
        cwd = root / "work"
        cwd.mkdir(mode=0o700)
        environment["PWD"] = str(cwd)
        base = {
            "update": "disable",
            "share": "disabled",
            "snapshots": False,
            "formatter": False,
            "lsp": False,
            "warming": False,
            "websearch": False,
            "plugins": [],
            "skills": [],
            "commands": {},
            "references": {},
            "mcp": {"servers": {}},
            "instructions": [],
            "compaction": {"auto": False},
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
            "policies": [
                {"action": "provider.use", "resource": "*", "effect": "deny"},
                {"action": "provider.use", "resource": "opencode", "effect": "allow"},
                {"action": "integration.use", "resource": "mcp:*", "effect": "deny"},
                {"action": "integration.use", "resource": "skill:*", "effect": "deny"},
            ],
            "agents": {name: {"disabled": True} for name in ("title", "summary", "compaction")},
        }
        config_path = root / "config" / "opencode" / "opencode.json"
        config_path.parent.mkdir(mode=0o700)
        config = _merge(base, self._config)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        config_path.chmod(0o600)
        if self.settings.api_key and data_home is None:
            environment["OPENCODE_API_KEY"] = self.settings.api_key
        self._process = await asyncio.create_subprocess_exec(
            binary,
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            "0",
            cwd=cwd,
            env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=65536,
            start_new_session=os.name == "posix",
        )
        ready = asyncio.get_running_loop().create_future()

        async def drain(stream: asyncio.StreamReader) -> None:
            buffer = b""
            while chunk := await stream.read(4096):
                if ready.done():
                    continue
                buffer = (buffer + chunk)[-65536:]
                match = re.search(rb"http://127\.0\.0\.1:([0-9]{1,5})(?=\s)", buffer)
                if match:
                    port = int(match[1])
                    if 0 < port < 65536:
                        ready.set_result(f"http://127.0.0.1:{port}")
                        buffer = b""

        process = self._process

        async def watch_exit() -> None:
            await process.wait()
            if not ready.done():
                ready.set_exception(failure(502, "Native OpenCode exited before readiness."))

        self._drains = [asyncio.create_task(drain(stream)) for stream in (process.stdout, process.stderr)]
        self._drains.append(asyncio.create_task(watch_exit()))
        self.base_url = await ready
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=httpx.BasicAuth("opencode", self._password),
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(self.settings.request_timeout, connect=self.settings.connect_timeout),
        )
        # A silently unauthenticated listener is not a usable backend.
        async with self._client.stream("GET", "/api/info", auth=None) as response:
            if response.status_code != 401:
                raise failure(502, "Native OpenCode did not enforce private-server authentication.")
        await self._json("GET", "/api/info", _startup=True)
        if data_home is not None:
            # The list route awaits native plugin activation; an individual GET does not.
            payload = await self._json("GET", "/api/integration", _startup=True)
            integrations = payload.get("data") if isinstance(payload, dict) else None
            matches = (
                [entry for entry in integrations if isinstance(entry, dict) and entry.get("id") == "opencode"]
                if isinstance(integrations, list)
                else []
            )
            connections = matches[0].get("connections") if len(matches) == 1 else None
            active = connections[0] if isinstance(connections, list) and connections else None
            if (
                not isinstance(active, dict)
                or active.get("type") != "credential"
                or active.get("method") != "oauth"
                or not isinstance(active.get("id"), str)
                or not active["id"]
                or active.get("status") is not None
            ):
                raise failure(
                    503,
                    "The selected native data home requires an active usable OpenCode Console OAuth "
                    "connection. API-key, environment and anonymous fallback are disabled in this mode.",
                )

    async def aclose(self) -> None:
        cleanup = asyncio.create_task(self._close())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def _close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        process, self._process = self._process, None
        if process is not None:

            def send_signal(*, kill: bool = False) -> None:
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL if kill else signal.SIGTERM)
                    elif process.returncode is None:
                        process.kill() if kill else process.terminate()
                except ProcessLookupError:
                    pass

            send_signal()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                pass
            finally:
                # The leader may exit while a descendant ignores termination.
                send_signal(kill=True)
            await process.wait()
        for task in self._drains:
            task.cancel()
        await asyncio.gather(*self._drains, return_exceptions=True)
        self._drains.clear()
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
        self.base_url = ""

    async def _read(self, response: httpx.Response) -> bytes:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > self.settings.max_response_bytes:
                raise failure(502, "Native response exceeds the configured byte limit.")
            data.extend(chunk)
        return bytes(data)

    async def _check(self, response: httpx.Response) -> None:
        if 300 <= response.status_code < 400:
            raise failure(502, "Native redirects are not allowed.")
        if response.status_code >= 400:
            raw = await self._read(response)
            try:
                payload = decode_json(raw)
                if not isinstance(payload, dict):
                    raise ValueError("Invalid native error envelope")
                payload = self._redact(payload)
            except (ValueError, RecursionError):
                raise failure(502, "Native OpenCode returned invalid error JSON.") from None
            status = response.status_code
            retry_after = self._redact(response.headers.get("retry-after"))
            if payload.get("_tag") == "ProviderRequestError":
                provider_status = payload.get("status")
                if type(provider_status) is int and 400 <= provider_status <= 599:
                    status = provider_status
                if retry_after is None:
                    retry_ms = payload.get("retryAfterMs")
                    if type(retry_ms) is int and retry_ms >= 0:
                        retry_after = str((retry_ms + 999) // 1000)
                    elif type(retry_ms) is float and math.isfinite(retry_ms) and retry_ms >= 0:
                        retry_after = str(math.ceil(retry_ms / 1000))
            raise NativeError(status, payload, retry_after)

    @asynccontextmanager
    async def _response(
        self,
        method: str,
        path: str,
        *,
        _startup: bool = False,
        **kwargs,
    ):
        if not path.startswith("/api/") or path.startswith("//"):
            raise ValueError("Only native API paths are allowed")
        if not _startup:
            await self.start()
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                async with self._client.stream(method, path, **kwargs) as response:
                    await self._check(response)
                    yield response
        except (httpx.TimeoutException, TimeoutError):
            raise failure(504, "Native OpenCode request timed out.") from None
        except httpx.RequestError:
            raise failure(502, "Native OpenCode connection failed.") from None

    async def get_json(self, path: str, params=None) -> Any:
        return await self._json("GET", path, params=params)

    async def post_json(self, path: str, body) -> Any:
        try:
            raw = json.dumps(body, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError):
            raise failure(400, "Native requests must contain valid JSON.") from None
        if len(raw) > self.settings.max_request_bytes:
            raise failure(413, "Native request exceeds the configured byte limit.")
        return await self._json("POST", path, content=raw, headers={"content-type": "application/json"})

    async def _json(self, method: str, path: str, **kwargs) -> Any:
        async with self._response(method, path, **kwargs) as response:
            raw = await self._read(response)
            if not raw and response.status_code == 204:
                return None
            try:
                return decode_json(raw)
            except ValueError:
                raise failure(502, "Native OpenCode returned invalid JSON.") from None
