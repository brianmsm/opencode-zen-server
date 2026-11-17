#!/usr/bin/env python3
"""Real OMP -> Bun generic chat/caller tools + native OpenCode Jev -> local fixture.

Run with only loopback in an isolated Linux network namespace:
  OMP_BIN=/absolute/path/to/omp OPENCODE_BIN=/absolute/path/to/opencode \\
    BUN_BIN=/absolute/path/to/bun unshare --user --map-root-user --net sh -c \\
    'ip link set lo up && exec .venv/bin/python scripts/smoke_omp.py'
All three binaries must be real installations, not HOME-dependent mise shims.
This proves controlled plumbing, not account access, model quality, or free quota.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

import uvicorn
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from zen_free_proxy.app import create_app
from zen_free_proxy.chat import BunChatBridge
from zen_free_proxy.config import Settings
from zen_free_proxy.native import NativeError, NativeServer
from zen_free_proxy.upstream import OpenCodeClient

CLIENT_KEY = "smoke-client-not-a-secret"
UPSTREAM_KEY = "smoke-upstream-not-a-secret"
CHAT = "glm-5.3-flash-free"
JUDGE = "jev-1.13-free"
MARKER = "OMP_PROXY_SMOKE_OK"
PROOF = "EVAL_TYPED_ANSWERS_VERIFIED"
REASONING = "SMOKE_NATIVE_REASONING_ROUNDTRIP"
READ_PROOF = "CALLER_READ_ALIAS_VERIFIED"
STATE = {"operation": "read", "modifiesFiles": False}
QUESTIONS = {
    "safe": {"type": "bool", "instructions": "Is this a read-only operation?"},
    "kind": {
        "type": "choice",
        "instructions": "Classify the operation.",
        "criteria": {"read": "Read only", "write": "Changes files"},
    },
    "risk": {
        "type": "score",
        "instructions": "Rate mutation risk.",
        "criteria": ["No changes", "Changes files"],
    },
}
WIRE_QUESTIONS = {
    key: {**question, "type": "noul" if key == "safe" else question["type"]}
    for key, question in QUESTIONS.items()
}
ANSWERS = {
    "safe": {"type": "noul", "noul": 0.875},
    "kind": {
        "type": "choice",
        "choice": "read",
        "probabilities": {"read": 0.75, "write": 0.25},
        "confidence": 0.75,
    },
    "risk": {"type": "score", "score": 0.25, "probabilities": {"0": 0.75, "1": 0.25}, "confidence": 0.75},
}
CELL = (
    f"const r = await judge({json.dumps(STATE)}, {json.dumps(QUESTIONS)});\n"
    "if (r.safe.bool !== 0.875 || r.kind.choice !== 'read' || "
    "r.kind.probabilities.read !== 0.75 || r.kind.confidence !== 0.75 || "
    "r.risk.score !== 0.25 || r.risk.probabilities['0'] !== 0.75 || "
    "r.risk.confidence !== 0.75) throw new Error('Typed judgment mismatch');\n"
    f"print('{PROOF}');"
)
TOOL_ARGS = {
    "language": "js",
    "code": CELL,
    "title": "Verify native judgments",
    "timeout": 20,
}


class Fixture(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *, reject=False):
        super().__init__(("127.0.0.1", 0), Handler)
        self.trace: list[tuple[str, dict]] = []
        self.failures: list[str] = []
        self.attempts: list[str] = []
        self.response_statuses: list[int] = []
        self.reject = reject
        self.lock = threading.Lock()
        self.proxy_chat_statuses: list[int] = []
        self.controller_status = "not_started"

    def handle_error(self, request, client_address):
        self.failures.append("Upstream handler failed (diagnostics withheld)")


class Handler(BaseHTTPRequestHandler):
    server: Fixture

    def log_message(self, *_):
        pass  # Never echo headers, bodies, or OMP diagnostics.

    def reply(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.server.response_statuses.append(status)

    def do_GET(self):
        self.server.failures.append("Unexpected controlled provider GET")
        self.reply({"error": "Unexpected route"}, 404)

    def do_POST(self):
        try:
            route = self.path if self.path in {"/v1/chat/completions", "/systemone"} else "unexpected"
            with self.server.lock:
                self.server.attempts.append(route)
            assert self.path in {"/v1/chat/completions", "/systemone"}, "Unexpected provider POST route"
            authorization = self.headers.get("Authorization")
            if self.path == "/systemone":
                assert authorization == f"Bearer {UPSTREAM_KEY}", "Native decision bearer mismatch"
            else:
                assert authorization in (None, "Bearer public"), "Chat forwarded private credentials"
            assert CLIENT_KEY not in json.dumps(dict(self.headers)), "Client credential leaked to provider"
            assert self.headers.get("Transfer-Encoding") is None, "Unexpected provider transfer encoding"
            length = int(self.headers.get("Content-Length", "0"))
            assert 0 < length <= 8 * 1024 * 1024, "Invalid provider request size"
            body = json.loads(self.rfile.read(length))
            assert isinstance(body, dict), "Provider body is not an object"
            expected_model = JUDGE if self.path == "/systemone" else CHAT
            assert body.get("model") == expected_model, "Unexpected fixture model or fallback"
            assert CLIENT_KEY not in json.dumps(body), "Client key leaked in provider body"
            if self.path == "/v1/chat/completions":
                assert UPSTREAM_KEY not in json.dumps(body) + json.dumps(dict(self.headers)), (
                    "Native account credential leaked to Bun chat"
                )
                assert self.headers.get("User-Agent") == "opencode/latest/2.2.5/cli", (
                    "Chat framing User-Agent drifted from captured native version"
                )
            with self.server.lock:
                paths = [path for path, _ in self.server.trace]
                if self.server.reject:
                    assert self.path == "/v1/chat/completions" and not paths, "Provider call after first 429"
                    self.server.trace.append((self.path, body))
                    self.reply(
                        {
                            "error": {
                                "message": "Controlled first rejection",
                                "type": "rate_limit_error",
                                "code": "smoke_429",
                            }
                        },
                        429,
                    )
                    return
                if self.path == "/systemone":
                    assert paths == ["/v1/chat/completions"], "Decision retried or out of order"
                    assert body == {"model": JUDGE, "state": STATE, "questions": WIRE_QUESTIONS}, (
                        "Native decision adapter changed typed request"
                    )
                    self.server.trace.append((self.path, body))
                    self.reply(
                        {
                            "model": JUDGE,
                            "answers": ANSWERS,
                            "usage": {"input_tokens": 10, "output_tokens": 6, "cost": 0},
                        }
                    )
                    return
                assert body["model"] == CHAT and body.get("stream") is True, "Wrong generic chat request"
                assert isinstance(body.get("messages"), list), "Missing generic chat messages"
                tools = body.get("tools", [])
                functions = [tool["function"] for tool in tools]
                self.server.tool_names = [function["name"] for function in functions]
                assert len(functions) == 8, "Expected six native framing gates plus two actual caller tools"
                evals = [
                    function
                    for function in functions
                    if {"language", "code"} <= function.get("parameters", {}).get("properties", {}).keys()
                ]
                assert len(evals) == 1, "Missing actual OMP eval schema"
                function = evals[0]
                read_alias = "omp_caller_" + hashlib.sha256(b"read").hexdigest()[:40]
                reads = [function for function in functions if function["name"] == read_alias]
                assert len(reads) == 1, "Missing unique aliased actual OMP read schema"
                read = reads[0]
                assert read["name"] != "read", "Caller read collided with injected native gate"
                assert "path" in read.get("parameters", {}).get("properties", {}), (
                    "Caller read schema changed"
                )
                self.server.read_args = {"path": "smoke-input.txt"}
                self.server.eval_args = dict(TOOL_ARGS)
                self.server.tool_contracts = {}
                for name, offered, arguments in (
                    ("read", read, self.server.read_args),
                    ("eval", function, self.server.eval_args),
                ):
                    schema = offered["parameters"]
                    properties = schema.get("properties", {})
                    required = schema.get("required", [])
                    if "i" in properties:
                        arguments["i"] = f"Verifying synthetic caller {name}"
                    contract = {
                        "required": required,
                        "properties": sorted(properties),
                        "fixture_argument_keys": sorted(arguments),
                        "timeout_bounds": {
                            key: properties.get("timeout", {}).get(key)
                            for key in ("type", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
                            if key in properties.get("timeout", {})
                        },
                        "argument_field_schemas": {
                            key: properties[key]
                            for key in ("i", "language", "title", "timeout", "reset")
                            if key in properties
                        },
                    }
                    self.server.tool_contracts[name] = contract
                    errors = list(Draft202012Validator(schema).iter_errors(arguments))
                    contract["validation_errors"] = [
                        {
                            "validator": error.validator,
                            "absolute_path": list(error.absolute_path),
                            "schema_path": list(error.schema_path),
                            "missing_required": sorted(set(error.validator_value) - error.instance.keys())
                            if error.validator == "required"
                            else [],
                        }
                        for error in errors[:8]
                    ]
                    assert not errors, f"Synthetic {name} arguments violate actual offered schema"
                if not paths:
                    assert not any(message.get("role") == "tool" for message in body["messages"]), (
                        "Unexpected initial tool result"
                    )
                    delta = {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": REASONING,
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "smoke_eval_1",
                                "type": "function",
                                "function": {
                                    "name": function["name"],
                                    "arguments": json.dumps(self.server.eval_args),
                                },
                            },
                            {
                                "index": 1,
                                "id": "smoke_read_1",
                                "type": "function",
                                "function": {
                                    "name": read["name"],
                                    "arguments": json.dumps(self.server.read_args),
                                },
                            },
                        ],
                    }
                    finish = "tool_calls"
                else:
                    assert paths == ["/v1/chat/completions", "/systemone"], (
                        "Chat retried, maintenance call occurred, or decision was skipped"
                    )
                    prior = [
                        message
                        for message in body["messages"]
                        if message.get("role") == "assistant" and message.get("tool_calls")
                    ]
                    assert len(prior) == 1 and prior[0].get("reasoning_content") == REASONING, (
                        "Resumed assistant lost its original reasoning"
                    )
                    results = [message for message in body["messages"] if message.get("role") == "tool"]
                    assert len(results) == 2 and {message.get("tool_call_id") for message in results} == {
                        "smoke_eval_1",
                        "smoke_read_1",
                    }, "Caller loop did not resume its original tool calls"
                    result_by_id = {message["tool_call_id"]: message for message in results}
                    assert PROOF in json.dumps(result_by_id["smoke_eval_1"].get("content")), (
                        "Real OMP eval did not verify fractional typed native answers"
                    )
                    assert READ_PROOF in json.dumps(result_by_id["smoke_read_1"].get("content")), (
                        "Real OMP read did not read the synthetic fixture file"
                    )
                    delta = {"role": "assistant", "content": MARKER}
                    finish = "stop"
                self.server.trace.append((self.path, body))
                self.chat_reply(delta, finish, bool(body.get("stream")))
        except (AssertionError, KeyError, ValueError, TypeError) as error:
            # Assertion messages are fixture-owned; never retain parser/body/header diagnostics.
            self.server.failures.append(
                str(error) if isinstance(error, AssertionError) else "Malformed provider request"
            )
            self.reply(
                {"error": {"message": "Smoke fixture rejected request", "type": "invalid_request_error"}}, 400
            )

    def chat_reply(self, delta, finish, stream):
        common = {"id": "chatcmpl-smoke", "created": 1, "model": CHAT}
        if not stream:
            message = {key: value for key, value in delta.items()}
            if "tool_calls" in message:
                message["tool_calls"] = [
                    {key: value for key, value in call.items() if key != "index"}
                    for call in message["tool_calls"]
                ]
            self.reply(
                {
                    **common,
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
                }
            )
            return
        chunks = [
            {
                **common,
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {key: value for key, value in delta.items() if key != "reasoning_content"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                **common,
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
            },
        ]
        if "reasoning_content" in delta:
            chunks.insert(
                0,
                {
                    **common,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "reasoning_content": delta["reasoning_content"]},
                            "finish_reason": None,
                        }
                    ],
                },
            )
        payload = (
            "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.server.response_statuses.append(200)


def diagnostic_summary(upstream, process, stage, stdout, stderr):
    """Emit bounded synthetic error details, never raw logs, headers or request bodies."""
    messages = []
    invalid_lines = 0
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            invalid_lines += 1
            continue
        if isinstance(event, dict) and event.get("type") == "message_end":
            message = event.get("message")
            if isinstance(message, dict):
                messages.append(message)
    assistants = [message for message in messages if message.get("role") == "assistant"]
    calls = [
        part
        for message in assistants
        for part in (message.get("content") if isinstance(message.get("content"), list) else [])
        if isinstance(part, dict) and part.get("type") == "toolCall"
    ]
    results = [message for message in messages if message.get("role") == "toolResult"]
    selected_errors = []
    for message in messages:
        if message.get("role") == "assistant" and message.get("stopReason") == "error":
            error_text = message.get("errorMessage")
        elif message.get("role") == "toolResult" and message.get("isError"):
            content = message.get("content")
            error_text = "\n".join(
                part["text"]
                for part in (content if isinstance(content, list) else [])
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        else:
            continue
        if not isinstance(error_text, str):
            continue
        for key in (CLIENT_KEY, UPSTREAM_KEY):
            error_text = error_text.replace(key, "[redacted-key]")
        error_text = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", error_text, flags=re.IGNORECASE)
        error_text = re.sub(r"(?<![\w])/[^\s\"'<>]+", "[redacted-path]", error_text)
        selected_errors.append(error_text[:600])
        if len(selected_errors) == 3:
            break
    diagnostic_text = "\n".join(selected_errors).lower()
    return {
        "stage": stage,
        "omp_exit": None if process is None else process.returncode,
        "attempted_routes": list(upstream.attempts),
        "accepted_routes": [path for path, _ in upstream.trace],
        "fixture_rejections": list(upstream.failures),
        "provider_response_statuses": list(upstream.response_statuses),
        "proxy_chat_statuses": list(upstream.proxy_chat_statuses),
        "controller_status": upstream.controller_status,
        "assistant_messages": len(assistants),
        "read_calls": sum(call.get("name") == "read" for call in calls),
        "eval_calls": sum(call.get("name") == "eval" for call in calls),
        "tool_results": len(results),
        "tool_errors": sum(bool(message.get("isError")) for message in results),
        "terminal_stop": sum(message.get("stopReason") == "stop" for message in assistants),
        "terminal_error": sum(message.get("stopReason") == "error" for message in assistants),
        "non_json_lines": invalid_lines,
        "selected_synthetic_errors": selected_errors,
        "offered_tool_contracts": getattr(upstream, "tool_contracts", {}),
        "selected_error_categories": [
            category
            for category in ("429", "timeout", "timed out", "schema", "invalid_request", "abort", "cancel")
            if category in diagnostic_text
        ],
    }


def run(*, reject=False):
    interfaces = {
        line.split(":", 1)[0].strip() for line in Path("/proc/self/net/dev").read_text().splitlines()[2:]
    }
    assert interfaces == {"lo"}, (
        "Run inside an isolated network namespace with only loopback (see script docstring)"
    )
    binary = Path(os.environ.get("OMP_BIN") or shutil.which("omp") or "").resolve()
    assert binary.is_file() and os.access(binary, os.X_OK), "Set OMP_BIN to an executable real OMP binary"
    assert "shims" not in binary.parts, (
        "OMP_BIN must be the real mise installation binary, not a shim (use mise which omp)"
    )
    native_binary = Path(os.environ.get("OPENCODE_BIN") or shutil.which("opencode") or "").resolve()
    assert native_binary.is_file() and os.access(native_binary, os.X_OK), (
        "Set OPENCODE_BIN to an executable installed native OpenCode"
    )
    assert "shims" not in native_binary.parts, "OPENCODE_BIN must not be a mise shim"
    bun_binary = Path(os.environ.get("BUN_BIN") or shutil.which("bun") or "").resolve()
    assert bun_binary.is_file() and os.access(bun_binary, os.X_OK), "Set BUN_BIN to a real Bun executable"
    assert "shims" not in bun_binary.parts, "BUN_BIN must not be a mise shim"
    for name, executable in (("OMP_BIN", binary), ("OPENCODE_BIN", native_binary), ("BUN_BIN", bun_binary)):
        with executable.open("rb") as file:
            prefix = file.read(8192)
        assert not prefix.startswith(b"#!"), (
            f"{name} points to a script launcher; use the installed executable itself "
            "so private HOME cannot trigger shim resolution or installation"
        )
    upstream = Fixture(reject=reject)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    listener = socket.socket()
    proxy_thread = None
    proxy = None
    process = None
    controller_thread = None
    controller_stop = threading.Event()
    rejection_complete = threading.Event()
    temporary_directory = tempfile.TemporaryDirectory(prefix="zen-omp-smoke-")
    stage = "native_catalog_startup"
    stdout = stderr = ""
    try:
        upstream_thread.start()
        upstream_url = f"http://127.0.0.1:{upstream.server_port}"
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        proxy_port = listener.getsockname()[1]
        settings = Settings(
            _env_file=None,
            use_keyring=False,
            host="127.0.0.1",
            port=proxy_port,
            api_key=UPSTREAM_KEY,
            allowed_client_keys=[CLIENT_KEY],
            opencode_binary=str(native_binary),
            bun_binary=str(bun_binary),
            opencode_data_home=None,
            catalog_ttl=0,
            request_timeout=60,
            connect_timeout=30,
        )
        controlled = {
            "plugins": ["-opencode.provider.opencode"],
            "providers": {
                "opencode": {
                    "env": ["OPENCODE_API_KEY"],
                    "models": {
                        model: {
                            "name": model,
                            "type": kind,
                            "disabled": False,
                            "package": package,
                            "settings": {"baseURL": endpoint, "apiKey": UPSTREAM_KEY},
                            "capabilities": {
                                "tools": kind == "chat",
                                "input": ["text"],
                                "output": ["text"],
                                "reasoning": {"supported": kind == "chat"},
                            },
                            "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}},
                            "limit": {"context": 32768, "output": 2048},
                        }
                        for model, kind, package, endpoint in (
                            (CHAT, "chat", "@opencode/ai/providers/openai-compatible", f"{upstream_url}/v1"),
                            (JUDGE, "decision", "@opencode/ai/providers/opencode/decisions", upstream_url),
                        )
                    },
                }
            },
        }
        servers = []

        def server_factory(settings, *, config=None):
            assert config is None, "Unexpected native per-chat configuration"
            server = NativeServer(settings, config=controlled)
            servers.append(server)
            return server

        native = OpenCodeClient(settings, server_factory=server_factory)
        chat = BunChatBridge(settings, native, upstream_url=f"{upstream_url}/v1/chat/completions")
        app = create_app(settings, client=native, chat=chat)
        startup_errors = []
        native_models = []
        versions = {}
        lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def diagnostic_lifespan(application):
            try:
                async with lifespan(application):
                    info = await native.server.get_json("/api/info")
                    assert isinstance(info.get("version"), str) and info["version"], (
                        "Authenticated native server did not identify its version"
                    )
                    versions["OpenCode"] = info["version"]
                    for kind in ("chat", "decision"):
                        payload = await native.server.get_json("/api/model", params={"types": kind})
                        native_models.extend(payload["data"])
                    yield
            except NativeError as error:
                message = error.message
                for server in servers:
                    message = server._redact(message)
                startup_errors.append(f"NativeError status={error.status} message={message[:1000]}")
                raise
            except Exception as error:
                startup_errors.append(type(error).__name__)
                raise

        app.router.lifespan_context = diagnostic_lifespan

        async def observed_app(scope, receive, send):
            if scope["type"] != "http" or scope.get("path") != "/v1/chat/completions":
                await app(scope, receive, send)
                return
            status = None

            async def observed_send(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    upstream.proxy_chat_statuses.append(status)
                    if status == 429:
                        rejection_complete.set()

            await app(scope, receive, observed_send)

        proxy = uvicorn.Server(
            uvicorn.Config(
                observed_app,
                log_level="critical",
                access_log=False,
                timeout_graceful_shutdown=5,
            )
        )

        async def serve():
            try:
                await proxy.serve(sockets=[listener])
            finally:
                await asyncio.gather(*(server.aclose() for server in servers))

        proxy_thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
        proxy_thread.start()
        deadline = time.monotonic() + 40
        while not proxy.started:
            assert proxy_thread.is_alive(), "Proxy failed to start: " + "; ".join(
                startup_errors or ["No lifespan diagnostic"]
            )
            assert time.monotonic() < deadline, "Proxy startup timed out"
            time.sleep(0.02)
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        request = Request(f"{proxy_url}/v1/models", headers={"Authorization": f"Bearer {CLIENT_KEY}"})
        with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
            listed = json.load(response)
        admitted = {model["id"] for model in listed["data"]}
        assert {CHAT, JUDGE} <= admitted, "Native fixture models missing; admitted IDs=" + json.dumps(
            sorted(admitted)
        )
        assert len(admitted) == len(listed["data"]), "Duplicate proxy catalog IDs"
        assert all(model.get("owned_by") == "opencode" for model in listed["data"]), (
            "Proxy catalog exposed another provider"
        )
        for model_id in admitted:
            sources = [
                model
                for model in native_models
                if model.get("id") == model_id and model.get("providerID") == "opencode"
            ]
            assert len(sources) == 1, "Admitted model lacks unique native opencode provenance"
            model = sources[0]
            assert model.get("enabled") is True and model.get("type") in {"chat", "decision"}, (
                "Proxy catalog admitted a disabled or unsupported native model"
            )
            costs = model.get("cost")
            assert (
                isinstance(costs, list)
                and costs
                and all(
                    set(tier) <= {"input", "output", "cache", "tier"}
                    and tier.get("input") == 0
                    and tier.get("output") == 0
                    and tier.get("cache") == {"read": 0, "write": 0}
                    for tier in costs
                )
            ), "Proxy catalog admitted a native model without explicit zero-price dimensions"
            if model_id in {CHAT, JUDGE}:
                expected_type = "chat" if model_id == CHAT else "decision"
                expected_package = (
                    "@opencode/ai/providers/openai-compatible"
                    if model_id == CHAT
                    else "@opencode/ai/providers/opencode/decisions"
                )
                assert model["type"] == expected_type and model.get("package") == expected_package, (
                    "Synthetic fixture bypassed its real native provider adapter"
                )
        assert not upstream.trace and not upstream.failures, "Catalog caused provider HTTP traffic"
        print("PASS real native catalog: only enabled, explicitly zero-price opencode models", flush=True)
        print("NATIVE_ADMITTED_IDS " + json.dumps(sorted(admitted)), flush=True)
        with nullcontext(temporary_directory.name) as temporary:
            root = Path(temporary)
            home, agent, cwd = root / "home", root / "agent", root / "cwd"
            for directory in (home, agent, cwd):
                directory.mkdir()
            (cwd / "smoke-input.txt").write_text(READ_PROOF + "\n")
            models = {
                "providers": {
                    "smoke-chat": {
                        "baseUrl": f"{proxy_url}/v1",
                        "api": "openai-completions",
                        "apiKey": CLIENT_KEY,
                        "models": [
                            {
                                "id": CHAT,
                                "name": "Controlled smoke chat",
                                "reasoning": True,
                                "compat": {
                                    "reasoningContentField": "reasoning_content",
                                    "requiresReasoningContentForToolCalls": True,
                                    "allowsSyntheticReasoningContentForToolCalls": False,
                                },
                                "contextWindow": 32768,
                                "maxTokens": 2048,
                                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                            }
                        ],
                    },
                    "smoke-judge": {
                        "baseUrl": proxy_url,
                        "api": "typesafe",
                        "apiKey": CLIENT_KEY,
                        "models": [
                            {
                                "id": JUDGE,
                                "name": "Controlled native judge",
                                "kind": "judge",
                                "contextWindow": 32768,
                                "maxTokens": 2048,
                                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                            }
                        ],
                    },
                }
            }
            # JSON is valid YAML; avoid an additional YAML dependency in this script.
            (agent / "models.yml").write_text(json.dumps(models))
            (agent / "config.yml").write_text(
                json.dumps(
                    {
                        "modelRoles": {"default": f"smoke-chat/{CHAT}", "judge": f"smoke-judge/{JUDGE}"},
                        "retry": {
                            "enabled": False,
                            "maxRetries": 0,
                            "modelFallback": False,
                            "fallbackChains": {"default": [], "judge": []},
                        },
                        "memory": {"backend": "off"},
                        "memories": {"enabled": False},
                        "dev": {"autoqa": False},
                        "marketplace": {"autoUpdate": "off"},
                    }
                )
            )
            # Do not inherit provider credentials, auth locations, proxy variables, or user settings.
            environment = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_CACHE_HOME": str(root / "cache"),
                "XDG_STATE_HOME": str(root / "state"),
                "PI_CODING_AGENT_DIR": str(agent),
                "PI_AUTO_QA": "0",
                "NO_COLOR": "1",
                "TMPDIR": str(root),
                "LANG": "C.UTF-8",
            }
            version = subprocess.run(
                [str(binary), "--version"],
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            match = re.search(r"\b\d+\.\d+\.\d+(?:[-+][\w.-]+)?\b", version.stdout)
            assert version.returncode == 0 and match, "OMP version probe failed"
            versions["OMP"] = match.group()
            print(
                f"ISOLATION interfaces=lo temporary_HOME_XDG_agent_cwd=yes "
                f"OMP={versions['OMP']} OpenCode={versions['OpenCode']}",
                flush=True,
            )
            command = [
                str(binary),
                "--no-context-files",
                "--no-extensions",
                "--no-skills",
                "--no-rules",
                "--no-title",
                "--no-session",
                "--no-lsp",
                "--tools",
                "read,eval",
                "--model",
                f"smoke-chat/{CHAT}",
                "-p",
                "--mode",
                "json",
                "--max-time",
                "45",
                "Use the caller read tool on smoke-input.txt and run the requested "
                "eval typed judgment check.",
            ]
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            if reject:
                # OMP 18.16 transport retries are independent of session retry.enabled.
                # Stop only our process, after the proxy has completed its actual 429.
                def stop_on_first_rejection():
                    upstream.controller_status = "waiting_for_completed_proxy_429"
                    while not controller_stop.is_set():
                        if rejection_complete.wait(0.01):
                            if process.poll() is not None:
                                upstream.controller_status = "exited_after_completed_proxy_429"
                                return
                            try:
                                os.killpg(process.pid, signal.SIGTERM)
                            except ProcessLookupError:
                                upstream.controller_status = "exited_after_completed_proxy_429"
                            else:
                                upstream.controller_status = "terminated_after_completed_proxy_429"
                            return
                        if process.poll() is not None:
                            upstream.controller_status = "exited_before_proxy_429"
                            return

                controller_thread = threading.Thread(target=stop_on_first_rejection, daemon=True)
                controller_thread.start()
            stage = "omp_running"
            try:
                stdout, stderr = process.communicate(timeout=60)
                stage = "omp_completed"
                controller_stop.set()
                if controller_thread is not None:
                    controller_thread.join(timeout=3)
            except subprocess.TimeoutExpired as error:
                stdout = error.stdout or ""
                stderr = error.stderr or ""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode("utf-8", errors="replace")
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", errors="replace")
                raise AssertionError("OMP exceeded the 60-second subprocess deadline") from None
            if not reject:
                assert process.returncode == 0, f"OMP exited {process.returncode}"
            events = []
            lines = stdout.splitlines()
            for index, line in enumerate(lines):
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    if (
                        reject
                        and upstream.controller_status == "terminated_after_completed_proxy_429"
                        and index == len(lines) - 1
                        and not stdout.endswith("\n")
                    ):
                        continue  # Our deliberate SIGTERM may interrupt the final JSON record.
                    raise AssertionError("OMP emitted non-JSON stdout (raw output withheld)") from None
            messages = [event["message"] for event in events if event.get("type") == "message_end"]
            if reject:
                assert [path for path, _ in upstream.trace] == ["/v1/chat/completions"], (
                    "First 429 caused retry/fallback"
                )
                assert not upstream.failures, "Request followed first provider rejection"
                assert upstream.attempts == ["/v1/chat/completions"], (
                    "Extra provider POST before cancellation"
                )
                assert upstream.response_statuses == [429], "Fixture did not complete exactly one HTTP 429"
                assert upstream.proxy_chat_statuses == [429], "Proxy did not complete exactly one HTTP 429"
                assert upstream.controller_status == "terminated_after_completed_proxy_429", (
                    "First-rejection controller did not cancel the owned OMP process"
                )
                assert not any(message.get("role") == "toolResult" for message in messages), (
                    "Tools ran after rejection"
                )
                assert not any(
                    part.get("type") == "toolCall"
                    for message in messages
                    if message.get("role") == "assistant"
                    for part in message.get("content", [])
                ), "OMP emitted tool calls after first rejection"
                assert MARKER not in stdout and PROOF not in stdout, "Rejection reported success"
                print(
                    "PASS first upstream/proxy HTTP 429: controller stopped owned OMP; "
                    "exactly one chat POST; no judge/tool/fallback/success",
                    flush=True,
                )
                return
            assistants = [message for message in messages if message.get("role") == "assistant"]
            assert any(
                part.get("type") == "thinking" and part.get("thinking") == REASONING
                for message in assistants
                for part in message.get("content", [])
            ), "OMP did not retain the real native reasoning delta"
            calls = [
                part
                for message in assistants
                for part in message.get("content", [])
                if part.get("type") == "toolCall"
            ]
            assert len(calls) == 2 and {call.get("name") for call in calls} == {"read", "eval"}, (
                "OMP did not execute exactly one caller read and one eval tool call"
            )
            call_by_name = {call["name"]: call for call in calls}
            assert call_by_name["eval"].get("arguments") == upstream.eval_args, "OMP eval arguments changed"
            assert call_by_name["read"].get("arguments") == upstream.read_args, (
                "Caller read arguments changed"
            )
            results = [message for message in messages if message.get("role") == "toolResult"]
            assert len(results) == 2 and all(not result.get("isError") for result in results), (
                "OMP caller tool result missing or failed"
            )
            assert PROOF in json.dumps(results), "OMP eval proof missing"
            assert READ_PROOF in json.dumps(results), "OMP caller read proof missing"
            final = "".join(
                part.get("text", "")
                for part in assistants[-1].get("content", [])
                if part.get("type") == "text"
            )
            assert MARKER in final.splitlines(), "OMP final response lacks the complete success marker line"
            assert assistants[-1].get("stopReason") == "stop", "OMP final response lacks successful terminal"
            assert not upstream.failures, "Controlled upstream rejected a request: " + "; ".join(
                upstream.failures
            )
            assert [path for path, _ in upstream.trace] == [
                "/v1/chat/completions",
                "/systemone",
                "/v1/chat/completions",
            ], "Unexpected request order or retry"
            print(
                "PASS real OMP read alias + eval -> native judge: "
                "fractional bool/noul, choice, score verified",
                flush=True,
            )
            print(
                "PASS anonymous Bun chat; native-only fake bearer; "
                "exactly 2 chat + 1 judge; marker line verified",
                flush=True,
            )
            print(
                "TRACE Bun chat -> actual OMP caller tools -> native SystemOne -> Bun continuation; "
                f"read_calls=1 eval_calls=1 tool_results=2 typed_calls=1 proof={PROOF}; final={MARKER}",
                flush=True,
            )
            print("CONTROLLED PROVIDER ONLY: no live/free quota or real credentials tested", flush=True)
    except BaseException:
        print(
            "SMOKE_DIAGNOSTIC " + json.dumps(diagnostic_summary(upstream, process, stage, stdout, stderr)),
            file=sys.stderr,
            flush=True,
        )
        raise
    finally:
        primary_error = sys.exc_info()[1]
        cleanup_errors = []

        def cleanup_step(label, action):
            try:
                action()
            except Exception as error:
                cleanup_errors.append(f"{label}:{type(error).__name__}")

        def stop_omp():
            if process is None:
                return
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)

        cleanup_step("omp_shutdown", stop_omp)
        controller_stop.set()
        if controller_thread is not None:
            cleanup_step("first_rejection_controller_join", lambda: controller_thread.join(timeout=3))
            if controller_thread.is_alive():
                cleanup_errors.append("first_rejection_controller_shutdown_incomplete")
        if proxy is not None:
            proxy.should_exit = True
        if proxy_thread is not None:
            cleanup_step("proxy_join", lambda: proxy_thread.join(timeout=10))
        if proxy_thread is not None and proxy_thread.is_alive():
            cleanup_errors.append("proxy_native_bun_shutdown_incomplete")
        cleanup_step("listener_close", listener.close)
        cleanup_step("fixture_shutdown", upstream.shutdown)
        cleanup_step("fixture_close", upstream.server_close)
        cleanup_step("fixture_join", lambda: upstream_thread.join(timeout=5))
        cleanup_step("temporary_state_cleanup", temporary_directory.cleanup)
        if cleanup_errors:
            detail = "Cleanup failed: " + "; ".join(cleanup_errors)
            if primary_error is not None:
                print("SECONDARY " + detail, file=sys.stderr, flush=True)
            else:
                print(
                    "SMOKE_DIAGNOSTIC "
                    + json.dumps(diagnostic_summary(upstream, process, stage, stdout, stderr)),
                    file=sys.stderr,
                    flush=True,
                )
                raise AssertionError(detail)
        else:
            print("CLEANUP owned OMP/native/Bun processes and temporary state removed", flush=True)


if __name__ == "__main__":
    if not __debug__:
        sys.exit("FAIL assertions must be enabled (do not use python -O)")
    try:
        run()
        run(reject=True)
    except (AssertionError, OSError, ValueError, subprocess.SubprocessError) as error:
        # OSError text can contain paths; do not dump subprocess/server diagnostics.
        message = str(error) if isinstance(error, AssertionError) else type(error).__name__
        print(f"FAIL {message}", file=sys.stderr)
        sys.exit(1)
