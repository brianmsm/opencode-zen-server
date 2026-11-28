"""Exercise the packaged worker through real Bun/UDS and loopback HTTP only."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1] / "src" / "zen_free_proxy"
SCOPE_A = "a" * 64
SCOPE_B = "b" * 64


def alias(name):
    return "omp_caller_" + hashlib.sha256(name.encode()).hexdigest()[:40]


def tool(name):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "Caller-owned " + name,
            "parameters": {
                "type": "object",
                "properties": {"token": {"type": "string"}},
                "required": ["token"],
                "additionalProperties": False,
            },
        },
    }


def body(tools=None, **kwargs):
    return {
        "model": "fixture-free",
        "messages": [{"role": "user", "content": "Controlled fixture"}],
        "tools": tools or [],
        **kwargs,
    }


def chunk(delta=None, finish=None, **kwargs):
    return {
        "id": "actual_fixture_id",
        "object": "chat.completion.chunk",
        "created": 123,
        "model": "fixture-free",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        **kwargs,
    }


def sse(*records, done=True):
    return "".join("data: " + json.dumps(record) + "\r\n\r\n" for record in records) + (
        "data: [DONE]\r\n\r\n" if done else ""
    )


def events(response):
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


@pytest.fixture
def worker():
    bun = shutil.which("bun")
    if bun is None:
        pytest.fail("Bun is required for the actual chat worker consumer tests")
    servers = []
    processes = []
    directories = []

    @contextmanager
    def launch(callback, **limits):
        captures = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                incoming = json.loads(self.rfile.read(int(self.headers["content-length"])))
                captures.append((incoming, {name.lower(): value for name, value in self.headers.items()}))
                callback(self, incoming)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        upstream.daemon_threads = True
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        servers.append((upstream, thread))
        directory = Path(tempfile.mkdtemp(prefix="zen-worker-", dir="/tmp"))
        directories.append(directory)
        socket = directory / "worker.sock"
        config = {
            "socketPath": str(socket),
            "token": "local-worker-secret",
            "upstreamUrl": f"http://127.0.0.1:{upstream.server_port}/chat/completions",
            "maxRequestBytes": 1024 * 1024,
            "maxResponseBytes": 1024 * 1024,
            "requestTimeoutMs": 5000,
            "framingPreamblePath": str(ROOT / "framing/native-preamble.txt"),
            "framingToolsPath": str(ROOT / "framing/native-tools.json"),
            "userAgent": "opencode/latest/2.2.5/cli",
            "identitySeed": "private-fixed-fixture-seed",
            **limits,
        }
        config_file = directory / "config.json"
        config_file.write_text(json.dumps(config))
        config_file.chmod(0o600)
        process = subprocess.Popen(
            [bun, str(ROOT / "chat_worker.mjs"), str(config_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": os.environ.get("PATH", ""), "HOME": str(directory)},
        )
        processes.append(process)
        assert select.select([process.stdout], [], [], 10)[0], "worker did not become ready"
        assert json.loads(process.stdout.readline()) == {"ready": True}
        assert socket.stat().st_mode & 0o777 == 0o600
        transport = httpx.HTTPTransport(uds=str(socket))
        with httpx.Client(
            transport=transport,
            base_url="http://localhost",
            headers={"Authorization": "Bearer local-worker-secret", "X-Zen-Client-Scope": SCOPE_A},
            timeout=10,
        ) as client:
            yield client, captures
        process.terminate()
        process.wait(timeout=10)
        assert not socket.exists()

    yield launch
    for process in processes:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        process.stdout.close()
        process.stderr.close()
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    for directory in directories:
        shutil.rmtree(directory)


def reply(handler, text, status=200, headers=None):
    encoded = text.encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
    handler.send_header("Content-Length", str(len(encoded)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    # Fragment across UTF-8, line and JSON boundaries, not just record boundaries.
    for start in range(0, len(encoded), 7):
        handler.wfile.write(encoded[start : start + 7])
    handler.wfile.flush()


def test_collision_schema_history_choice_and_stable_namespace(worker):
    def upstream(handler, incoming):
        name = incoming["tool_choice"]["function"]["name"]
        reply(
            handler,
            sse(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "real_call_id",
                                "type": "function",
                                "function": {"name": name, "arguments": '{"token":"x"}'},
                            }
                        ]
                    }
                ),
                chunk(finish="tool_calls"),
            ),
        )

    read = tool("read")
    existing = tool(alias("read"))
    request = body([read, existing], tool_choice={"type": "function", "function": {"name": "read"}})
    request["messages"] = [
        {"role": "system", "content": "Use read for caller data."},
        {
            "role": "assistant",
            "reasoning_content": "real thinking",
            "tool_calls": [
                {
                    "id": "old_id",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"token":"old"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "old_id", "name": "read", "content": "old result"},
        {"role": "assistant", "reasoning_content": "", "content": "Continue"},
    ]
    request["messages"].extend(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "removed_id",
                        "type": "function",
                        "function": {"name": alias("read"), "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "removed_id",
                "name": alias("read"),
                "content": "old alias result",
            },
        ]
    )
    with worker(upstream) as (client, captures):
        first = client.post("/chat", json=request)
        assert first.status_code == 200
        call = next(
            record["choices"][0]["delta"]["tool_calls"][0]
            for record in events(first)
            if record.get("choices") and record["choices"][0]["delta"].get("tool_calls")
        )
        assert call == {
            "index": 0,
            "id": "real_call_id",
            "type": "function",
            "function": {"name": "read", "arguments": '{"token":"x"}'},
        }
        request["tools"].pop()
        assert client.post("/chat", json=request).status_code == 200
        for payload, headers in captures:
            session = headers["x-opencode-session"]
            assert session.startswith("ses_") and len(session) == 4 + 12 + 14
            assert all(character in "0123456789abcdef" for character in session[4:16])
            assert session[16:].isalnum()
            caller_read = next(item for item in payload["tools"] if item["function"]["name"] == alias("read"))
            assert caller_read == {**read, "function": {**read["function"], "name": alias("read")}}
            assert payload["messages"][1]["tool_calls"][0]["function"]["name"] == alias("read")
            assert payload["messages"][2]["name"] == alias("read")
            assert payload["messages"][1]["reasoning_content"] == "real thinking"
            assert "reasoning_content" not in payload["messages"][3]
            assert payload["messages"][4]["tool_calls"][0]["function"]["name"] == alias(alias("read"))
            assert payload["messages"][5]["name"] == alias(alias("read"))
            assert alias("read") in payload["messages"][0]["content"]
            assert "Use read for caller data." in payload["messages"][0]["content"]
            assert payload["stream"] is True
            assert headers["authorization"] == "Bearer public"
            assert "local-worker-secret" not in json.dumps(headers)
        assert any(item["function"]["name"] == alias(alias("read")) for item in captures[0][0]["tools"])
        assert captures[0][1]["x-opencode-session"] == captures[1][1]["x-opencode-session"]


def test_fragmented_multiple_calls_reasoning_usage_and_multiline_sse(worker):
    def upstream(handler, incoming):
        records = [
            chunk({"reasoning_content": ""}),
            chunk({"reasoning_content": "actual reasoning"}),
            chunk({"content": "Unicode ✓"}),
        ]
        for index, name in enumerate([alias("read"), "eval"]):
            records += [
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": f"id_{index}",
                                "function": {"name": name[:4], "arguments": '{"token":'},
                            }
                        ]
                    }
                ),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": f"id_{index}",
                                "function": {"name": name[4:], "arguments": '"x"}'},
                            }
                        ]
                    }
                ),
            ]
        records += [
            chunk(finish="tool_calls", usage={"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3})
        ]
        text = sse(*records)
        text = text.replace('"object":', '\r\ndata: "object":', 1)
        reply(handler, text)

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("read"), tool("eval")], tool_choice="required"))
        assert response.status_code == 200
        records = events(response)
        deltas = [item["choices"][0]["delta"] for item in records if item["choices"]]
        assert [delta["reasoning_content"] for delta in deltas if "reasoning_content" in delta] == [
            "actual reasoning"
        ]
        assert [delta["content"] for delta in deltas if "content" in delta] == ["Unicode ✓"]
        calls = [call for delta in deltas for call in delta.get("tool_calls", [])]
        assert [
            (call["index"], call["id"], call["function"]["name"], call["function"]["arguments"])
            for call in calls
        ] == [(0, "id_0", "read", '{"token":"x"}'), (1, "id_1", "eval", '{"token":"x"}')]
        assert any(record.get("usage", {}).get("total_tokens") == 3 for record in records)
        assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize(
    "scenario",
    ["gate", "required", "named", "none", "bad_args", "no_finish", "no_done", "error", "after_done"],
)
@pytest.mark.parametrize("prefix_text", [False, True])
def test_protocol_and_choice_failures_never_success(worker, scenario, prefix_text):
    def upstream(handler, incoming):
        prefix = [chunk({"content": "actual prefix"})] if prefix_text else []
        if scenario in {"gate", "none", "bad_args"}:
            name = "read" if scenario == "gate" else "eval"
            args = "[]" if scenario == "bad_args" else "{}"
            records = [
                chunk(
                    {"tool_calls": [{"index": 0, "id": "id", "function": {"name": name, "arguments": args}}]}
                ),
                chunk(finish="tool_calls"),
            ]
        elif scenario == "error":
            records = [{"error": {"message": "controlled failure", "code": "fixture_error"}}]
        else:
            records = [] if scenario == "no_finish" else [chunk(finish="stop")]
        text = sse(*(prefix + records), done=scenario != "no_done")
        if scenario == "after_done":
            text += sse(chunk({"content": "late"}))
        reply(handler, text)

    choice = (
        "required"
        if scenario == "required"
        else {"type": "function", "function": {"name": "eval"}}
        if scenario == "named"
        else "none"
        if scenario == "none"
        else "auto"
    )
    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval")], tool_choice=choice))
        assert response.status_code == (200 if prefix_text else 502)
        assert "[DONE]" not in response.text
        if prefix_text:
            assert events(response)[-1]["error"]
            assert "actual prefix" in response.text
        else:
            assert response.json()["error"]


def test_status_retry_after_and_no_retry(worker):
    def upstream(handler, incoming):
        reply(
            handler,
            json.dumps({"error": {"message": "controlled quota", "code": "fixture.quota"}}),
            429,
            {"Retry-After": "86400"},
        )

    with worker(upstream) as (client, captures):
        response = client.post("/chat", json=body())
        assert response.status_code == 429
        assert response.headers["retry-after"] == "86400"
        assert response.json()["error"]["code"] == "fixture.quota"
        assert len(captures) == 1


def test_request_response_caps_and_local_auth(worker):
    def upstream(handler, incoming):
        with suppress(BrokenPipeError, ConnectionResetError):
            reply(handler, sse(chunk({"content": "x" * 5000}), chunk(finish="stop")))

    with worker(upstream, maxRequestBytes=1024, maxResponseBytes=2048) as (client, captures):
        assert client.post("/chat", json=body(), headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert not captures
        assert (
            client.post("/chat", json=body(messages=[{"role": "user", "content": "x" * 2000}])).status_code
            == 413
        )
        assert not captures
        response = client.post("/chat", json=body())
        assert response.status_code == 502
        assert "[DONE]" not in response.text


def test_concurrent_scopes_do_not_leak_tools_or_identity(worker):
    barrier = threading.Barrier(2)

    def upstream(handler, incoming):
        caller = next(
            item for item in incoming["tools"] if item["function"]["description"].startswith("Caller-owned")
        )
        barrier.wait(timeout=5)
        reply(
            handler,
            sse(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": caller["function"]["name"],
                                "function": {"name": caller["function"]["name"], "arguments": "{}"},
                            }
                        ]
                    }
                ),
                chunk(finish="tool_calls"),
            ),
        )

    with worker(upstream) as (client, captures):

        def request(name, scope):
            response = client.post("/chat", json=body([tool(name)]), headers={"X-Zen-Client-Scope": scope})
            assert response.status_code == 200
            return next(
                record["choices"][0]["delta"]["tool_calls"][0]["function"]["name"]
                for record in events(response)
                if record.get("choices") and record["choices"][0]["delta"].get("tool_calls")
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(request, "read", SCOPE_A)
            second = pool.submit(request, "terminal_fixture", SCOPE_B)
            assert first.result(timeout=10) == "read"
            assert second.result(timeout=10) == "terminal_fixture"
        assert len(captures) == 2
        assert captures[0][1]["x-opencode-session"] != captures[1][1]["x-opencode-session"]
        assert captures[0][1]["x-opencode-project"] != captures[1][1]["x-opencode-project"]


def test_disconnect_cancels_actual_upstream_fetch(worker):
    disconnected = threading.Event()

    def upstream(handler, incoming):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            handler.wfile.write(sse(chunk({"content": "first actual text"}), done=False).encode())
            handler.wfile.flush()
            for _ in range(200):
                handler.wfile.write(b": keepalive\n\n")
                handler.wfile.flush()
                time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError):
            disconnected.set()

    with worker(upstream) as (client, captures):
        with client.stream("POST", "/chat", json=body()) as response:
            assert response.status_code == 200
            assert "first actual text" in next(response.iter_lines())
        assert disconnected.wait(timeout=3), (
            "actual upstream socket remained alive after downstream cancellation"
        )
        assert len(captures) == 1


def test_timeout_aborts_fetch_and_redirect_is_not_followed(worker):
    def slow(handler, incoming):
        time.sleep(0.2)
        with suppress(BrokenPipeError, ConnectionResetError):
            reply(handler, sse(chunk(finish="stop")))

    with worker(slow, requestTimeoutMs=50) as (client, captures):
        response = client.post("/chat", json=body())
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "upstream_timeout"
        assert len(captures) == 1

    def redirect(handler, incoming):
        reply(handler, "", status=307, headers={"Location": "/must-not-follow"})

    with worker(redirect) as (client, captures):
        response = client.post("/chat", json=body())
        assert response.status_code == 502
        assert len(captures) == 1


@pytest.mark.parametrize("parallel", [False, True, None])
@pytest.mark.parametrize("prefix_text", [False, True])
def test_parallel_tool_call_policy_is_enforced_before_publishing(worker, parallel, prefix_text):
    def upstream(handler, incoming):
        records = [chunk({"content": "actual prefix"})] if prefix_text else []
        records.append(
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": f"actual_call_{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": "{}"},
                        }
                        for index, name in enumerate(["eval", "lookup"])
                    ]
                }
            )
        )
        records.append(chunk(finish="tool_calls"))
        reply(handler, sse(*records))

    request = body([tool("eval"), tool("lookup")])
    if parallel is not None:
        request["parallel_tool_calls"] = parallel
    with worker(upstream) as (client, captures):
        response = client.post("/chat", json=request)
        assert len(captures) == 1
        if parallel is False:
            assert response.status_code == (200 if prefix_text else 502)
            assert "[DONE]" not in response.text
            if prefix_text:
                records = events(response)
                assert records[-1]["error"]["message"] == "Upstream violated parallel_tool_calls false"
                assert not any(
                    choice["delta"].get("tool_calls")
                    for record in records
                    for choice in record.get("choices", [])
                )
            else:
                assert response.json()["error"]["message"] == "Upstream violated parallel_tool_calls false"
        else:
            assert response.status_code == 200
            assert response.text.endswith("data: [DONE]\n\n")
            names = [
                call["function"]["name"]
                for record in events(response)
                for choice in record.get("choices", [])
                for call in choice["delta"].get("tool_calls", [])
            ]
            assert names == ["eval", "lookup"]


def test_nullable_tool_fragments_preserve_actual_call_identity_name_and_arguments(worker):
    actual_arguments = '{"token": "actual fixture argument"}'

    def upstream(handler, incoming):
        name = incoming["tool_choice"]["function"]["name"]
        records = [
            chunk({"reasoning_content": "actual reasoning", "tool_calls": None}),
            chunk({"tool_calls": [{"index": 0, "id": None, "function": None}]}),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "genuine_call_id",
                            "type": "function",
                            "function": {"name": name[:3], "arguments": ""},
                        }
                    ]
                }
            ),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": None,
                            "type": "function",
                            "function": {"name": None, "arguments": actual_arguments[:10]},
                        }
                    ]
                }
            ),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "",
                            "function": {"name": name[3:], "arguments": None},
                        }
                    ]
                }
            ),
            chunk({"tool_calls": [{"index": 0, "function": None}]}),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "genuine_call_id",
                            "function": {"name": None, "arguments": actual_arguments[10:]},
                        }
                    ]
                }
            ),
            chunk(finish="tool_calls"),
        ]
        reply(handler, sse(*records))

    with worker(upstream) as (client, _):
        response = client.post(
            "/chat",
            json=body([tool("read")], tool_choice={"type": "function", "function": {"name": "read"}}),
        )
        assert response.status_code == 200
        records = events(response)
        deltas = [choice["delta"] for record in records for choice in record.get("choices", [])]
        assert [delta["reasoning_content"] for delta in deltas if "reasoning_content" in delta] == [
            "actual reasoning"
        ]
        calls = [call for delta in deltas for call in delta.get("tool_calls", [])]
        assert calls == [
            {
                "index": 0,
                "id": "genuine_call_id",
                "type": "function",
                "function": {"name": "read", "arguments": actual_arguments},
            }
        ]
        assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter", "tool_calls"])
@pytest.mark.parametrize("tail_content,tail_tools", [("", None), (None, [])])
def test_empty_duplicate_finish_tail_preserves_usage_and_one_terminal(
    worker, reason, tail_content, tail_tools
):
    actual_usage = {
        "prompt_tokens": 2,
        "completion_tokens": 3,
        "total_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 1},
        "completion_tokens_details": {"reasoning_tokens": 1},
        "cost": 0,
        "opencode": {"fixture": "genuine upstream extension"},
    }

    def upstream(handler, incoming):
        delta = {"content": "actual final text"}
        if reason == "tool_calls":
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "actual_tail_call",
                        "type": "function",
                        "function": {"name": "eval", "arguments": '{"token":"x"}'},
                    }
                ]
            }
        reply(
            handler,
            sse(
                chunk(delta),
                chunk(finish=reason),
                chunk(
                    {
                        "role": "assistant",
                        "content": tail_content,
                        "reasoning_content": "",
                        "tool_calls": tail_tools,
                    },
                    finish=reason,
                    usage=actual_usage,
                ),
            ),
        )

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval")]))
        assert response.status_code == 200
        records = events(response)
        assert [
            choice["finish_reason"]
            for record in records
            for choice in record.get("choices", [])
            if choice["finish_reason"] is not None
        ] == [reason]
        assert [record for record in records if "usage" in record] == [
            {
                "id": "actual_fixture_id",
                "object": "chat.completion.chunk",
                "model": "fixture-free",
                "created": 123,
                "choices": [],
                "usage": actual_usage,
            }
        ]
        calls = [
            call
            for record in records
            for choice in record.get("choices", [])
            for call in choice["delta"].get("tool_calls", [])
        ]
        if reason == "tool_calls":
            assert calls == [
                {
                    "index": 0,
                    "id": "actual_tail_call",
                    "type": "function",
                    "function": {"name": "eval", "arguments": '{"token":"x"}'},
                }
            ]
        else:
            assert not calls
            assert (
                "".join(
                    choice["delta"].get("content", "")
                    for record in records
                    for choice in record.get("choices", [])
                )
                == "actual final text"
            )
        assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize("choice", ["auto", "none", "required"])
def test_null_tool_collection_is_not_a_fabricated_call(worker, choice):
    def upstream(handler, incoming):
        reply(handler, sse(chunk({"tool_calls": None}), chunk(finish="stop")))

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval")], tool_choice=choice))
        if choice == "required":
            assert response.status_code == 502
            assert response.json()["error"]
            assert "[DONE]" not in response.text
        else:
            assert response.status_code == 200
            assert not any(
                choice["delta"].get("tool_calls")
                for record in events(response)
                for choice in record.get("choices", [])
            )
            assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize(
    "scenario",
    [
        "new_text",
        "new_reasoning",
        "new_refusal",
        "new_tool",
        "conflicting_finish",
        "wrong_role",
        "unknown_data",
        "missing_done",
        "provider_error",
    ],
)
@pytest.mark.parametrize("prefix_text", [False, True])
def test_empty_tail_tolerance_never_masks_meaningful_or_failed_stream(worker, scenario, prefix_text):
    def upstream(handler, incoming):
        records = [chunk({"content": "actual prefix"})] if prefix_text else []
        records += [
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "actual_before_tail",
                            "function": {"name": "eval", "arguments": '{"token":"x"}'},
                        }
                    ]
                }
            ),
            chunk(finish="tool_calls"),
        ]
        delta = {"role": "assistant", "content": ""}
        finish = "tool_calls"
        if scenario == "new_text":
            delta["content"] = "genuine but forbidden late text"
        elif scenario == "new_reasoning":
            delta["reasoning_content"] = "genuine but forbidden late reasoning"
        elif scenario == "new_refusal":
            delta["refusal"] = "genuine but forbidden late refusal"
        elif scenario == "new_tool":
            delta["tool_calls"] = [
                {
                    "index": 1,
                    "id": "late_actual_call",
                    "function": {"name": "lookup", "arguments": '{"token":"x"}'},
                }
            ]
        elif scenario == "conflicting_finish":
            finish = "stop"
        elif scenario == "wrong_role":
            delta["role"] = "user"
        elif scenario == "unknown_data":
            delta["provider_extra"] = "new unrecognized data"
        records.append(
            chunk(
                delta,
                finish=finish,
                usage={
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            )
        )
        if scenario == "provider_error":
            records.append(
                {
                    "error": {
                        "message": "actual upstream tail failure",
                        "type": "provider_error",
                        "code": "fixture.tail",
                    }
                }
            )
        reply(handler, sse(*records, done=scenario != "missing_done"))

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval"), tool("lookup")]))
        # A genuine usage chunk can precede discovering a missing DONE or later error.
        has_output = prefix_text or scenario in {"missing_done", "provider_error"}
        assert response.status_code == (200 if has_output else 502)
        assert "[DONE]" not in response.text
        records = events(response) if response.status_code == 200 else []
        assert not any(
            choice["delta"].get("tool_calls") for record in records for choice in record.get("choices", [])
        )
        error = records[-1]["error"] if records else response.json()["error"]
        assert error
        if scenario == "provider_error":
            assert error["code"] == "fixture.tail"


@pytest.mark.parametrize(
    "scenario",
    [
        "conflicting_id",
        "duplicate_id",
        "numeric_id",
        "wrong_function",
        "wrong_name",
        "wrong_arguments",
        "wrong_collection",
        "missing_id",
        "missing_name",
        "missing_arguments",
    ],
)
def test_nullable_tolerance_does_not_accept_invalid_actual_tool_data(worker, scenario):
    def upstream(handler, incoming):
        first = {
            "index": 0,
            "id": "actual_first_id",
            "type": "function",
            "function": {"name": "eval", "arguments": '{"token":"x"}'},
        }
        if scenario == "missing_id":
            first["id"] = None
        elif scenario == "missing_name":
            first["function"]["name"] = None
        elif scenario == "missing_arguments":
            first["function"]["arguments"] = None
        records = [chunk({"tool_calls": [first]})]
        fragment = {"index": 0}
        if scenario == "conflicting_id":
            fragment["id"] = "different_nonempty_id"
        elif scenario == "duplicate_id":
            fragment = {
                "index": 1,
                "id": "actual_first_id",
                "function": {"name": "lookup", "arguments": '{"token":"x"}'},
            }
        elif scenario == "numeric_id":
            fragment["id"] = 0
        elif scenario == "wrong_function":
            fragment["function"] = "not a function object"
        elif scenario == "wrong_name":
            fragment["function"] = {"name": False}
        elif scenario == "wrong_arguments":
            fragment["function"] = {"arguments": {}}
        records.append(chunk({"tool_calls": {} if scenario == "wrong_collection" else [fragment]}))
        records.append(chunk(finish="tool_calls"))
        reply(handler, sse(*records))

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval"), tool("lookup")]))
        assert response.status_code == 502
        assert response.json()["error"]
        assert "[DONE]" not in response.text


def test_advancing_created_timestamps_preserve_first_identity_and_actual_deltas(worker):
    actual_usage = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}
    actual_arguments = '{"token": "actual value"}'

    def upstream(handler, incoming):
        reply(
            handler,
            sse(
                chunk({"reasoning_content": "actual reasoning", "tool_calls": None}),
                chunk({"content": "actual text"}),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "genuine_timestamp_call",
                                "type": "function",
                                "function": {"name": "eval", "arguments": ""},
                            }
                        ]
                    },
                    created=123,
                ),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": None,
                                "type": "function",
                                "function": {"name": None, "arguments": actual_arguments[:10]},
                            }
                        ]
                    },
                    created=124,
                ),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": None,
                                "function": {"name": None, "arguments": actual_arguments[10:]},
                            }
                        ]
                    },
                    created=124,
                ),
                chunk(finish="tool_calls", created=125),
                chunk(choices=[], usage=actual_usage, created=126),
            ),
        )

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval")]))
        assert response.status_code == 200
        records = events(response)
        assert {record["created"] for record in records} == {123}
        assert {record["id"] for record in records} == {"actual_fixture_id"}
        assert {record["model"] for record in records} == {"fixture-free"}
        deltas = [choice["delta"] for record in records for choice in record.get("choices", [])]
        assert "".join(delta.get("content", "") for delta in deltas) == "actual text"
        assert "".join(delta.get("reasoning_content", "") for delta in deltas) == "actual reasoning"
        assert [call for delta in deltas for call in delta.get("tool_calls", [])] == [
            {
                "index": 0,
                "id": "genuine_timestamp_call",
                "type": "function",
                "function": {"name": "eval", "arguments": actual_arguments},
            }
        ]
        assert [record["usage"] for record in records if "usage" in record] == [actual_usage]
        assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize(
    "invalid",
    [
        "missing_created",
        "null_created",
        "string_created",
        "fractional_created",
        "boolean_created",
        "array_created",
        "changed_id",
        "changed_model",
    ],
)
@pytest.mark.parametrize("phase", ["first", "arguments", "usage"])
def test_timestamp_tolerance_keeps_identity_and_integer_metadata_checks(worker, invalid, phase):
    def upstream(handler, incoming):
        records = [
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "genuine_metadata_call",
                            "function": {"name": "eval", "arguments": '{"token":'},
                        }
                    ]
                }
            ),
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": None,
                            "function": {"name": None, "arguments": '"x"}'},
                        }
                    ]
                },
                created=124,
            ),
            chunk(finish="tool_calls", created=125),
            chunk(
                choices=[],
                created=126,
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            ),
        ]
        target = records[{"first": 0, "arguments": 1, "usage": 3}[phase]]
        if invalid == "missing_created":
            target.pop("created")
        elif invalid == "null_created":
            target["created"] = None
        elif invalid == "string_created":
            target["created"] = "124"
        elif invalid == "fractional_created":
            target["created"] = 124.5
        elif invalid == "boolean_created":
            target["created"] = True
        elif invalid == "array_created":
            target["created"] = []
        elif invalid == "changed_id":
            target["id"] = "different_completion_id"
        elif invalid == "changed_model":
            target["model"] = "different_completion_model"
        reply(handler, sse(*records))

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body([tool("eval")]))
        # opencode 2.3.x streams reasoning deltas and usage tails under fresh
        # completion ids; only a model change rejects now, the id may drift.
        if invalid == "changed_id":
            assert response.status_code == 200
            assert response.text.endswith("data: [DONE]\n\n")
        else:
            assert response.status_code == 502
            assert response.json()["error"]
            assert "[DONE]" not in response.text


def test_usage_tail_with_fresh_id_passes_with_canonical_identity(worker):
    def upstream(handler, incoming):
        reply(
            handler,
            sse(
                chunk({"content": "hola"}),
                chunk(finish="stop"),
                {
                    **chunk(
                        choices=[],
                        created=126,
                        usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    ),
                    "id": "chatcmpl-different-fresh-uuid",
                },
            ),
        )

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body())
        assert response.status_code == 200
        records = events(response)
        assert all(record["id"] == records[0]["id"] for record in records if "id" in record)
        usage_records = [record for record in records if record.get("usage")]
        assert usage_records and usage_records[0]["usage"]["total_tokens"] is not None
        assert response.text.endswith("data: [DONE]\n\n")


def test_reasoning_delta_under_fresh_completion_id_keeps_canonical_identity(worker):
    def upstream(handler, incoming):
        reply(
            handler,
            sse(
                chunk({"role": "assistant", "content": ""}),
                {**chunk({"reasoning_content": "The"}, created=124), "id": "chatcmpl-fresh-uuid-phase"},
                chunk({"content": "OK"}),
                chunk(finish="stop"),
            ),
        )

    with worker(upstream) as (client, _):
        response = client.post("/chat", json=body())
        assert response.status_code == 200
        records = events(response)
        assert all(record["id"] == records[0]["id"] for record in records if "id" in record)
        reasoning = "".join(
            record["choices"][0]["delta"].get("reasoning_content", "")
            for record in records
            if record.get("choices")
        )
        assert "The" in reasoning
        assert response.text.endswith("data: [DONE]\n\n")


def test_framing_preamble_resolves_per_request(worker):
    def upstream(handler, incoming):
        reply(handler, sse(chunk({"content": "ok"}), chunk(finish="stop")))

    with worker(upstream) as (client, captures):
        request = body()
        request["_zen_model_name"] = "Beam Free"
        assert client.post("/chat", json=request).status_code == 200
        system = captures[0][0]["messages"][0]["content"]
        assert "Name: Beam Free" in system
        assert "Model ID: fixture-free" in system
        assert "_zen_model_name" not in json.dumps(captures[0][0])
        assert re.search(r"Today's date: [A-Z][a-z]{2} [A-Z][a-z]{2} \d{2} \d{4}", system)
        assert "{{" not in system


def test_reasoning_alias_maps_to_native_history_field():
    from zen_free_proxy.chat import NativeError, _messages

    mapped = _messages([{"role": "assistant", "content": "done", "reasoning": "omp echo"}])
    assert mapped[0]["reasoning_content"] == "omp echo"
    # reasoning_content wins over reasoning when both are present.
    both = _messages(
        [{"role": "assistant", "content": "done", "reasoning": "ignored", "reasoning_content": "kept"}]
    )
    assert both[0]["reasoning_content"] == "kept"
    # Empty or non-string values keep the existing strictness.
    assert "reasoning_content" not in _messages(
        [{"role": "assistant", "content": "done", "reasoning": ""}]
    )[0]
    with pytest.raises(NativeError) as wrong_type:
        _messages([{"role": "assistant", "content": "done", "reasoning": 5}])
    assert wrong_type.value.status == 400


def test_deprecated_upstream_error_evicts_the_model():
    import types

    from zen_free_proxy.catalog import Catalog
    from zen_free_proxy.chat import ChatTurn

    def fixture_row():
        return {
            "providerID": "opencode",
            "id": "minimax-m3.1-flash-free",
            "enabled": True,
            "type": "chat",
            "package": "@opencode/ai/providers/openai-compatible",
            "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
        }

    catalog = Catalog()
    catalog.apply([fixture_row()])
    turn = ChatTurn(
        types.SimpleNamespace(client=types.SimpleNamespace(catalog=catalog)),
        {"model": "minimax-m3.1-flash-free"},
        SCOPE_A,
    )
    turn._evict_if_deprecated(410, {"type": "ModelDeprecated"})
    assert catalog.get("minimax-m3.1-flash-free") is None
    assert catalog.is_blocked("minimax-m3.1-flash-free")
    # A non-deprecation failure must not evict anything.
    fresh = Catalog()
    fresh.apply([fixture_row()])
    turn = ChatTurn(
        types.SimpleNamespace(client=types.SimpleNamespace(catalog=fresh)),
        {"model": "minimax-m3.1-flash-free"},
        SCOPE_A,
    )
    turn._evict_if_deprecated(400, {"type": "invalid_request_error"})
    assert fresh.get("minimax-m3.1-flash-free") is not None
