from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from typing import Any

import uvicorn

from .app import APP_FACTORY, create_app
from .config import Settings, get_settings

#: Settings whose environment variable name differs from the ``ZEN_PROXY_`` + field
#: name rule. Used to hand CLI overrides to uvicorn's reload subprocess.
ENV_NAMES = {
    "host": "ZEN_PROXY_HOST",
    "port": "ZEN_PROXY_PORT",
    "opencode_binary": "ZEN_PROXY_OPENCODE_BINARY",
    "bun_binary": "ZEN_PROXY_BUN_BINARY",
    "opencode_data_home": "ZEN_PROXY_OPENCODE_DATA_HOME",
    "log_level": "ZEN_PROXY_LOG_LEVEL",
    "api_key": "ZEN_API_KEY",
    "allowed_client_keys": "ZEN_PROXY_ALLOWED_CLIENT_KEYS",
    "use_keyring": "ZEN_PROXY_USE_KEYRING",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zen-free-proxy",
        description="OpenAI-compatible proxy for the free models on OpenCode Zen.",
        epilog="Command line options win over environment variables and .env.",
    )
    parser.add_argument("--host", metavar="ADDR", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", metavar="PORT", type=int, help="bind port (default: 8787)")
    parser.add_argument(
        "--api-key",
        metavar="KEY",
        help="account key passed privately to OpenCode. Visible in argv; prefer --keyring.",
    )
    parser.add_argument(
        "--opencode-binary",
        metavar="PATH",
        help="OpenCode executable (default: opencode)",
    )
    parser.add_argument(
        "--bun-binary",
        metavar="PATH",
        help="compiled Bun executable for isolated generic chat (default: bun)",
    )
    parser.add_argument(
        "--opencode-data-home",
        metavar="PATH",
        help=(
            "share an existing native OAuth data home (XDG parent containing opencode/); "
            "OpenCode refreshes OAuth and writes sessions there; no API key is sent to the backend."
        ),
    )
    parser.add_argument(
        "--allowed-client-keys",
        metavar="CSV_OR_JSON",
        dest="allowed_client_keys",
        help="required client keys as CSV or JSON; empty keys are ignored.",
    )
    parser.add_argument(
        "--keyring",
        dest="use_keyring",
        action="store_true",
        default=None,
        help=(
            "read account and local client credentials from the desktop keyring (authoritative); "
            "with --opencode-data-home, read only the client credential."
        ),
    )
    parser.add_argument(
        "--log-level",
        metavar="LEVEL",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
        help="log level (default: info)",
    )
    parser.add_argument("--reload", action="store_true", help="auto-reload on code changes (dev only)")
    parser.add_argument(
        "--watch-stdin",
        dest="watch_stdin",
        action="store_true",
        help="exit when stdin reaches EOF (lets a parent that dies, even killed, take this server down)",
    )
    return parser


def overrides_from(args: argparse.Namespace) -> dict[str, Any]:
    """Settings the caller actually asked for, as Settings constructor keywords."""
    overrides: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "api_key": args.api_key,
        "opencode_binary": args.opencode_binary,
        "bun_binary": args.bun_binary,
        "opencode_data_home": args.opencode_data_home,
        "log_level": args.log_level,
        "use_keyring": args.use_keyring,
    }
    if args.allowed_client_keys is not None:
        overrides["allowed_client_keys"] = args.allowed_client_keys
    return {key: value for key, value in overrides.items() if value is not None}


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    credential_override = args.api_key is not None or args.allowed_client_keys is not None
    if args.use_keyring and credential_override:
        parser.error("--keyring cannot be combined with --api-key or --allowed-client-keys")
    overrides = overrides_from(args)
    if args.api_key is not None:
        # Inspect the selected auth source without touching the keyring.
        auth_source = Settings(
            **(overrides | {"use_keyring": False, "api_key": None, "allowed_client_keys": []})
        )
        if auth_source.opencode_data_home is not None:
            parser.error("--api-key cannot be combined with an OpenCode OAuth data home")
    settings = Settings(**overrides) if overrides else get_settings()
    if settings.use_keyring and credential_override:
        parser.error("keyring mode cannot be combined with --api-key or --allowed-client-keys")

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    log = logging.getLogger("zen_free_proxy")
    if args.watch_stdin:
        import signal
        import threading

        def _stdin_watch() -> None:
            try:
                while sys.stdin.buffer.read(1):
                    pass
            except OSError:
                pass
            # EOF or closed stdin: the spawning parent is gone (or being SIGKILLed,
            # the kernel closes the pipe). Take the server with it.
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_stdin_watch, daemon=True).start()
    if args.reload:
        # uvicorn re-imports the app in a subprocess under --reload, so an app object
        # cannot carry the overrides across. Pass them through the environment instead.
        handoff = {
            key: getattr(settings, key)
            for key in overrides
            if not settings.use_keyring or key not in ("api_key", "allowed_client_keys")
        }
        if settings.use_keyring:
            handoff["use_keyring"] = True
        os.environ.update(_env_for(handoff))
        uvicorn.run(
            APP_FACTORY,
            factory=True,
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
            reload=True,
        )
        return

    log.debug("startup overrides: %s", sorted(overrides))
    code = 0
    try:
        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
            # A hung chat stream must not pin the listener open forever: after
            # this grace the server stops accepting and exits (children reaped
            # by the app shutdown), instead of a limbo that makes every other
            # omp process spawn a doomed replacement.
            timeout_graceful_shutdown=30,
        )
    except SystemExit as exc:
        # uvicorn exits via sys.exit on a failed bind/startup; any exception
        # here must skip CPython finalization: the --watch-stdin daemon thread
        # sits blocked in a native read() and finalization would abort
        # (SIGABRT + coredump) racing its dealloc.
        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
    finally:
        os._exit(code)


def _env_for(overrides: dict[str, Any]) -> dict[str, str]:
    env = {}
    for key, value in overrides.items():
        if key in ENV_NAMES:
            env[ENV_NAMES[key]] = (
                json.dumps(value) if isinstance(value, list) else "" if value is None else str(value)
            )
    return env


if __name__ == "__main__":
    main()
