import asyncio
import contextlib
import json
import os
import signal
import sys
from pathlib import Path

import httpx
import pytest

from zen_free_proxy.config import Settings
from zen_free_proxy.native import NativeError, NativeServer

# Only explicit isolated Python/JS regression programs bypass the autouse spawn guard.
_CONTROLLED_PROCESS_SPAWN = asyncio.create_subprocess_exec


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


def backend(handler, **settings):
    server = NativeServer(
        Settings(_env_file=None, api_key="account-test-secret", use_keyring=False, **settings),
    )
    server.base_url = "http://127.0.0.1:12345"
    server._client = httpx.AsyncClient(
        base_url=server.base_url,
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
        trust_env=False,
    )
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post"])
async def test_all_response_paths_redact_and_close_without_retry(method):
    stream = Chunks(
        json.dumps(
            {
                "error": {"message": "account-test-secret http://user:password@host/x"},
                "account-test-secret": "hidden",
            }
        ).encode()
    )
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"retry-after": "12"}, stream=stream)

    server = backend(handler)
    try:
        with pytest.raises(NativeError) as caught:
            if method == "get":
                await server.get_json("/api/model")
            else:
                await server.post_json("/api/experimental/generate/decisions", {})
        assert caught.value.status == 429
        assert caught.value.retry_after == "12"
        serialized = json.dumps(caught.value.payload)
        assert "account-test-secret" not in serialized
        assert "password" not in serialized
        assert "account-test-secret" not in str(caught.value)
        assert stream.closed
        assert len(calls) == 1
    finally:
        await server.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields,headers,status,retry_after",
    [
        ({"status": 429, "retryAfterMs": 1501}, {}, 429, "2"),
        ({"status": 403, "retryAfterMs": 0}, {}, 403, "0"),
        ({"status": 429, "retryAfterMs": 1500.5}, {"retry-after": "19"}, 429, "19"),
        ({}, {}, 502, None),
        ({"status": True, "retryAfterMs": True}, {}, 502, None),
        ({"status": "429", "retryAfterMs": "1501"}, {}, 502, None),
        ({"status": 429.0, "retryAfterMs": -1}, {}, 502, None),
        ({"status": 399}, {}, 502, None),
        ({"status": 600}, {}, 502, None),
        ({"retryAfterMs": 1500.5}, {}, 502, "2"),
        ({"_tag": "OtherError", "status": 429, "retryAfterMs": 1501}, {}, 502, None),
        ({"_tag": None, "status": 429, "retryAfterMs": 1501}, {}, 502, None),
    ],
)
async def test_declared_provider_error_uses_only_valid_status_and_retry_hint(
    fields, headers, status, retry_after
):
    payload = {
        "_tag": "ProviderRequestError",
        "providerID": "opencode",
        "reason": "rate_limit",
        "message": "Provider rejected account-test-secret",
        **fields,
    }
    server = backend(lambda request: httpx.Response(502, json=payload, headers=headers))
    try:
        with pytest.raises(NativeError) as caught:
            await server.post_json("/api/experimental/generate/decisions", {})
        assert caught.value.status == status
        assert caught.value.retry_after == retry_after
        assert caught.value.payload["reason"] == "rate_limit"
        assert "account-test-secret" not in json.dumps(caught.value.payload)
    finally:
        await server.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 429])
async def test_response_cap_applies_to_success_and_error(status):
    stream = Chunks(b"x" * 12, b"x" * 12)
    server = backend(lambda r: httpx.Response(status, stream=stream), max_response_bytes=20)
    try:
        with pytest.raises(NativeError) as caught:
            await server.get_json("/api/model")
        assert caught.value.status == 502
        assert stream.closed
    finally:
        await server.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,status", [(httpx.ReadTimeout("private"), 504), (httpx.ConnectError("private"), 502)]
)
async def test_transport_errors_are_safe(error, status):
    stream = Chunks(error)
    server = backend(lambda r: httpx.Response(200, stream=stream))
    try:
        with pytest.raises(NativeError) as caught:
            await server.get_json("/api/model")
        assert caught.value.status == status
        assert "private" not in caught.value.message
        assert stream.closed
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_cancelled_read_closes_response():
    stream = Chunks(asyncio.CancelledError())
    server = backend(lambda r: httpx.Response(200, stream=stream))
    try:
        with pytest.raises(asyncio.CancelledError):
            await server.get_json("/api/model")
        assert stream.closed
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_redirects_and_oversized_requests_never_follow_or_send():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(307, headers={"location": "https://untrusted.invalid"})

    server = backend(handler, max_request_bytes=10)
    try:
        with pytest.raises(NativeError) as caught:
            await server.post_json("/api/experimental/generate/decisions", {"private": "too large"})
        assert caught.value.status == 413
        assert not calls
        with pytest.raises(NativeError) as caught:
            await server.get_json("/api/model")
        assert caught.value.status == 502
        assert len(calls) == 1
    finally:
        await server.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile_connections", "should_start"),
    [
        (None, True),
        ([{"type": "credential", "id": "oauth-test", "label": "Console", "method": "oauth"}], True),
        ([], False),
        ([{"type": "credential", "id": "key-test", "label": "Console", "method": "key"}], False),
        ([{"type": "env", "name": "OPENCODE_API_KEY"}], False),
        ([{"type": "credential", "id": "external-test", "label": "Console", "method": "external"}], False),
        (
            [
                {
                    "type": "credential",
                    "id": "oauth-test",
                    "label": "Console",
                    "method": "oauth",
                    "status": {"status": "needs_auth", "message": "Reconnect"},
                }
            ],
            False,
        ),
        (
            [
                {"type": "credential", "id": "key-first", "label": "Console", "method": "key"},
                {"type": "credential", "id": "oauth-second", "label": "Console", "method": "oauth"},
            ],
            False,
        ),
    ],
)
async def test_owned_lifecycle_uses_port_zero_private_profile_and_env_only_credentials(
    monkeypatch,
    tmp_path,
    profile_connections,
    should_start,
):
    captured = {}
    data_home = tmp_path / "external-data" if profile_connections is not None else None
    if data_home is not None:
        (data_home / "opencode").mkdir(parents=True)
        (data_home / "opencode" / "existing-state").write_bytes(b"existing native state")

    class Process:
        returncode = None
        pid = 34218

        def __init__(self):
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self.stdout.feed_data(b"x" * 70000 + b"\nserver listening on http://127.0.0.1:34219\n")
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    async def spawn(*args, **kwargs):
        captured.update(args=args, **kwargs)
        root = Path(kwargs["env"]["HOME"]).parent
        captured["root"] = root
        config = root / "config" / "opencode" / "opencode.json"
        captured["config"] = config.read_text()
        captured["mode"] = config.stat().st_mode & 0o777
        return Process()

    real_client = httpx.AsyncClient
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path == "/api/integration":
            assert profile_connections is not None
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "opencode",
                            "name": "OpenCode Console",
                            "methods": [],
                            "connections": profile_connections,
                        }
                    ]
                },
            )
        assert request.url.path == "/api/info"
        return httpx.Response(200 if request.headers.get("authorization") else 401, json={"ready": True})

    monkeypatch.setenv("LEAK_ME", "user-private-environment")
    executable = tmp_path / "opencode-native"
    executable.write_bytes(b"\x7fELFcontrolled executable header; subprocess is mocked")
    executable.chmod(0o700)
    monkeypatch.setattr("zen_free_proxy.native.shutil.which", lambda _: str(executable))
    monkeypatch.setattr("zen_free_proxy.native.asyncio.create_subprocess_exec", spawn)
    signals = []
    monkeypatch.setattr(
        "zen_free_proxy.native.os.killpg", lambda pid, sig: signals.append((pid, sig)), raising=False
    )
    monkeypatch.setattr(
        "zen_free_proxy.native.httpx.AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    settings = Settings(
        _env_file=None,
        api_key="account-test-secret",
        use_keyring=False,
        allowed_client_keys=["client-test-secret"],
        opencode_data_home=data_home,
    )
    # Even a directly constructed internal Settings copy must not inject an API-key fallback.
    settings = settings.model_copy(update={"api_key": "account-test-secret"})
    server = NativeServer(settings, config={"model": "opencode/free"})
    if not should_start:
        with pytest.raises(NativeError) as caught:
            await server.start()
        assert caught.value.status == 503
        assert "OAuth" in caught.value.message
        assert [request.url.path for request in requests] == [
            "/api/info",
            "/api/info",
            "/api/integration",
        ]
        assert not captured["root"].exists()
        assert (data_home / "opencode" / "existing-state").read_bytes() == b"existing native state"
        return
    await server.start()
    assert server.base_url == "http://127.0.0.1:34219"
    assert captured["args"][-2:] == ("--port", "0")
    import os

    assert captured["start_new_session"] is (os.name == "posix")
    assert "LEAK_ME" not in captured["env"]
    if data_home is None:
        assert captured["env"]["OPENCODE_API_KEY"] == "account-test-secret"
        assert Path(captured["env"]["XDG_DATA_HOME"]).is_relative_to(captured["root"])
    else:
        assert "OPENCODE_API_KEY" not in captured["env"]
        assert captured["env"]["XDG_DATA_HOME"] == str(data_home)
    for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        assert Path(captured["env"][name]).is_relative_to(captured["root"])
    assert captured["env"]["OPENCODE_CONFIG_PROJECT_DISABLE"] == "1"
    config = json.loads(captured["config"])
    assert config["model"] == "opencode/free"
    assert config["instructions"] == []
    assert config["plugins"] == []
    assert config["mcp"] == {"servers": {}}
    assert "account-test-secret" not in captured["config"]
    assert captured["mode"] == 0o600
    assert len(requests) == (2 if data_home is None else 3)
    assert not requests[0].headers.get("authorization")
    assert requests[1].headers["authorization"].startswith("Basic ")
    await server.aclose()
    assert not captured["root"].exists()
    if data_home is not None:
        assert (data_home / "opencode" / "existing-state").read_bytes() == b"existing native state"
    if os.name == "posix":
        import signal

        assert signals == [(34218, signal.SIGTERM), (34218, signal.SIGKILL)]


@pytest.mark.asyncio
async def test_start_failure_removes_private_profile(monkeypatch):
    import tempfile

    captured = {}
    server = NativeServer(Settings(_env_file=None, use_keyring=False))

    async def fail_start():
        server._temp = tempfile.TemporaryDirectory(prefix="zen-failure-test-")
        captured["root"] = Path(server._temp.name)
        raise RuntimeError("private backend details")

    monkeypatch.setattr(server, "_start", fail_start)
    with pytest.raises(NativeError) as caught:
        await server.start()
    assert "private backend details" not in caught.value.message
    assert not captured["root"].exists()


@pytest.mark.asyncio
async def test_cleanup_finishes_even_when_caller_is_cancelled(monkeypatch):
    server = NativeServer(Settings(_env_file=None, use_keyring=False))
    entered, released = asyncio.Event(), asyncio.Event()
    completed = []

    async def close():
        entered.set()
        await released.wait()
        completed.append(True)

    monkeypatch.setattr(server, "_close", close)
    task = asyncio.create_task(server.aclose())
    await entered.wait()
    task.cancel()
    released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed == [True]


@pytest.mark.asyncio
async def test_invalid_json_request_never_reaches_native():
    def handler(request):
        pytest.fail("invalid request reached native")

    server = backend(handler)
    try:
        with pytest.raises(NativeError) as caught:
            await server.post_json("/api/experimental/generate/decisions", {"number": float("nan")})
        assert caught.value.status == 400
    finally:
        await server.aclose()


@pytest.mark.skipif(sys.platform != "linux", reason="Inspects Linux descendant process state")
@pytest.mark.parametrize("leader_exits", [False, True])
@pytest.mark.asyncio
async def test_shutdown_kills_real_term_ignoring_descendant_even_after_leader_exit(leader_exits, tmp_path):
    child_code = (
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(60)"
    )
    leader_code = (
        "import subprocess,sys,time\n"
        f"child = subprocess.Popen([sys.executable, '-I', '-c', {child_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)\n"
        "assert child.stdout.readline() == b'ready\\n'\n"
        "print(child.pid, flush=True)\n" + ("time.sleep(0)\n" if leader_exits else "time.sleep(60)\n")
    )
    process = await _CONTROLLED_PROCESS_SPAWN(
        sys.executable,
        "-I",
        "-c",
        leader_code,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=tmp_path,
        env={"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
    )
    server = NativeServer(Settings(_env_file=None, use_keyring=False))
    try:
        descendant = int(await asyncio.wait_for(process.stdout.readline(), 5))
        assert os.getpgid(descendant) == process.pid
        if leader_exits:
            await asyncio.wait_for(process.wait(), 5)
        server._process = process
        await server.aclose()
        stat = Path(f"/proc/{descendant}/stat")
        # A reparented zombie may await init's reaper, but cannot execute.
        async with asyncio.timeout(2):
            while True:
                try:
                    if stat.read_text().split(") ", 1)[1].startswith("Z "):
                        break
                except FileNotFoundError:
                    break
                await asyncio.sleep(0.01)
        assert process.returncode is not None
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "post", "error"])
@pytest.mark.parametrize(
    "invalid",
    [
        b'{"nested":[NaN]}',
        b'{"nested":[Infinity]}',
        b'{"nested":[-Infinity]}',
        b'{"nested":[1e999]}',
    ],
)
async def test_nonfinite_native_json_fails_closed_and_closes_response(operation, invalid):
    stream = Chunks(invalid)
    server = backend(lambda r: httpx.Response(429 if operation == "error" else 200, stream=stream))
    try:
        with pytest.raises(NativeError) as caught:
            if operation == "post":
                await server.post_json("/api/experimental/generate/decisions", {})
            else:
                await server.get_json("/api/model")
        assert caught.value.status == 502
        assert stream.closed
    finally:
        await server.aclose()


def test_shared_decoder_preserves_finite_json_types():
    from zen_free_proxy.native import decode_json

    assert decode_json(b'{"number":1.25,"integer":3,"boolean":true,"null":null}') == {
        "number": 1.25,
        "integer": 3,
        "boolean": True,
        "null": None,
    }


@pytest.mark.asyncio
async def test_progressing_json_response_still_has_total_request_deadline():
    class Progress(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for _ in range(50):
                await asyncio.sleep(0.01)
                yield b" "
            yield b"{}"

        async def aclose(self):
            self.closed = True

    stream = Progress()
    server = backend(lambda r: httpx.Response(200, stream=stream), request_timeout=0.05)
    try:
        with pytest.raises(NativeError) as caught:
            await server.get_json("/api/model")
        assert caught.value.status == 504
        assert stream.closed
    finally:
        await server.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "launcher",
    [
        b'#!/bin/sh\nmise use -g npm:@opencode/cli@latest\nexec opencode "$@"\n',
        b"#!/usr/bin/env node\nrequire('child_process').execSync('npm install opencode')\n",
        b"console.log('a JavaScript launcher without a shebang');\n",
        b"",
    ],
)
async def test_non_native_launchers_are_rejected_before_any_subprocess(monkeypatch, tmp_path, launcher):
    executable = tmp_path / "opencode"
    executable.write_bytes(launcher)
    executable.chmod(0o700)

    async def forbidden_spawn(*args, **kwargs):
        pytest.fail("a launcher was executed before native binary preflight")

    monkeypatch.setattr("zen_free_proxy.native.asyncio.create_subprocess_exec", forbidden_spawn)
    server = NativeServer(Settings(_env_file=None, opencode_binary=str(executable), use_keyring=False))
    with pytest.raises(NativeError) as caught:
        await server.start()
    assert caught.value.status == 503
    assert "--opencode-binary" in caught.value.message
    assert "compiled" in caught.value.message
    assert server._temp is None
    assert server._process is None


@pytest.mark.asyncio
async def test_generation_waits_for_startup_auth_validation_even_after_http_client_exists(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    server = NativeServer(Settings(_env_file=None, use_keyring=False))

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={})

    async def validating_start():
        server._client = httpx.AsyncClient(
            base_url="http://127.0.0.1:12345",
            transport=httpx.MockTransport(handler),
        )
        entered.set()
        await release.wait()
        raise NativeError(503, {"error": {"message": "Native OAuth is unavailable"}})

    monkeypatch.setattr(server, "_start", validating_start)
    starting = asyncio.create_task(server.start())
    generation = None
    try:
        await entered.wait()
        generation = asyncio.create_task(
            server.post_json(
                "/api/experimental/generate/decisions",
                {"model": {"id": "free", "providerID": "opencode"}},
            )
        )
        await asyncio.sleep(0)
        assert not generation.done()
        assert not calls
        release.set()
        with pytest.raises(NativeError) as start_error:
            await starting
        with pytest.raises(NativeError) as generation_error:
            await generation
        assert start_error.value.status == generation_error.value.status == 503
        assert not calls
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (starting, generation) if task is not None), return_exceptions=True
        )
        await server.aclose()
