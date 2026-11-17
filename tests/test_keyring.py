from __future__ import annotations

import subprocess
from importlib import import_module
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from zen_free_proxy import keyring
from zen_free_proxy.app import APP_FACTORY, create_app
from zen_free_proxy.config import Settings, get_settings


@pytest.fixture
def vault(monkeypatch):
    items = {"upstream": b"account-secret", "client": b"local-secret"}
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=items[argv[-1]], stderr=b"untrusted-secret")

    monkeypatch.setattr(keyring.subprocess, "run", run)
    return items, calls


def test_keyring_is_authoritative_and_credentials_stay_separate(monkeypatch, vault):
    monkeypatch.setenv("ZEN_API_KEY", "stale-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "[broken-json")
    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")
    settings = Settings()
    assert settings.api_key == "account-secret"
    assert settings.allowed_client_keys == ["local-secret"]
    assert "account-secret" not in repr(settings)
    assert "local-secret" not in repr(settings)


def test_env_mode_never_queries_keyring(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("environment mode queried the keyring")

    monkeypatch.setattr(keyring.subprocess, "run", unexpected)
    settings = Settings(api_key="env-account", allowed_client_keys=["env-client"])
    assert settings.api_key == "env-account"
    assert settings.allowed_client_keys == ["env-client"]


@pytest.mark.parametrize("missing", ["upstream", "client"])
def test_missing_item_prevents_app_creation_without_fallback(monkeypatch, vault, missing):
    items, _ = vault
    items[missing] = b""
    monkeypatch.setenv("ZEN_API_KEY", "fallback-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "fallback-client")
    with pytest.raises(ValidationError) as error:
        create_app(Settings(use_keyring=True))
    assert "fallback-account" not in str(error.value)
    assert "fallback-client" not in str(error.value)


@pytest.mark.parametrize("failure", ["missing", "timeout", "denied"])
def test_access_loss_prevents_factory_startup(monkeypatch, failure):
    marker = "sensitive-output"

    def run(argv, **kwargs):
        if failure == "missing":
            raise FileNotFoundError(marker)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 10, output=marker, stderr=marker)
        return SimpleNamespace(returncode=1, stdout=marker.encode(), stderr=marker.encode())

    monkeypatch.setattr(keyring.subprocess, "run", run)
    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")
    module, name = APP_FACTORY.split(":")
    with pytest.raises(ValidationError) as error:
        getattr(import_module(module), name)()
    assert marker not in str(error.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\n",
        b"secret\n",
        b" secret",
        b"secret ",
        b"sec\nret",
        b"secret\r\n",
        b"secret\tvalue",
        b"secret\x00",
        b"secret\xff",
    ],
)
def test_malformed_keyring_secret_fails_closed(vault, raw):
    items, _ = vault
    items["client"] = raw
    with pytest.raises(ValidationError) as error:
        Settings(use_keyring=True)
    assert "account-secret" not in str(error.value)


@pytest.mark.parametrize("use_keyring", [False, True])
def test_account_secret_cannot_be_used_as_local_key(vault, use_keyring):
    items, _ = vault
    items["client"] = items["upstream"]
    with pytest.raises(ValidationError):
        Settings(use_keyring=use_keyring, api_key="account-secret", allowed_client_keys=["account-secret"])


@pytest.mark.parametrize("field", ["api_key", "allowed_client_keys"])
def test_unsafe_environment_credentials_are_not_exposed(field):
    secret = "secret\nheader"
    with pytest.raises(ValidationError) as error:
        Settings(**{field: secret if field == "api_key" else [secret]})
    assert secret not in str(error.value)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("option", ["--api-key", "--allowed-client-keys"])
def test_explicit_cli_credential_conflicts_precede_lookup(monkeypatch, option, capsys):
    from zen_free_proxy.__main__ import main

    def unexpected(*args, **kwargs):
        pytest.fail("conflicting options queried the keyring")

    monkeypatch.setattr(keyring.subprocess, "run", unexpected)
    with pytest.raises(SystemExit) as error:
        main(["--keyring", option, "sensitive-argument"])
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "sensitive-argument" not in message


@pytest.mark.parametrize("explicit_flag", [True, False])
def test_reload_handoff_does_not_export_keyring_secrets(monkeypatch, vault, explicit_flag):
    cli = import_module("zen_free_proxy.__main__")
    monkeypatch.setenv("ZEN_API_KEY", "stale-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "stale-client")
    if not explicit_flag:
        monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")
    observed = []

    def run(app, **kwargs):
        import os

        assert os.environ["ZEN_API_KEY"] == "stale-account"
        assert os.environ["ZEN_PROXY_ALLOWED_CLIENT_KEYS"] == "stale-client"
        assert "account-secret" not in os.environ.values()
        assert "local-secret" not in os.environ.values()
        items, _ = vault
        items.update(upstream=b"new-account", client=b"new-client")
        get_settings.cache_clear()
        worker = get_settings()
        observed.append((worker.api_key, worker.allowed_client_keys))

    monkeypatch.setattr(cli.uvicorn, "run", run)
    cli.main((["--keyring"] if explicit_flag else []) + ["--reload", "--port", "9876"])
    assert observed == [("new-account", ["new-client"])]


def test_keyring_cli_overrides_disabled_dotenv(monkeypatch, tmp_path, vault):
    from zen_free_proxy.__main__ import build_parser, overrides_from

    (tmp_path / ".env").write_text("ZEN_PROXY_USE_KEYRING=0\nZEN_API_KEY=old\n")
    settings = Settings(**overrides_from(build_parser().parse_args(["--keyring"])))
    assert settings.use_keyring is True
    assert settings.api_key == "account-secret"


def test_environment_mode_overrides_dotenv(monkeypatch, tmp_path, vault):
    (tmp_path / ".env").write_text("ZEN_PROXY_USE_KEYRING=0\nZEN_API_KEY=old\n")
    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")
    assert Settings().api_key == "account-secret"


@pytest.mark.parametrize("option", ["--api-key", "--allowed-client-keys"])
def test_environment_enabled_keyring_rejects_cli_credential_overrides(monkeypatch, vault, option, capsys):
    from zen_free_proxy.__main__ import main

    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")
    with pytest.raises(SystemExit) as error:
        main([option, "sensitive-argument"])
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "sensitive-argument" not in message


def test_explicit_disabled_mode_overrides_environment(monkeypatch):
    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")

    def unexpected(*args, **kwargs):
        pytest.fail("explicit environment mode queried the keyring")

    monkeypatch.setattr(keyring.subprocess, "run", unexpected)
    settings = Settings(use_keyring=False, api_key="env-account", allowed_client_keys=["env-client"])
    assert settings.use_keyring is False
    assert settings.api_key == "env-account"


def test_keyring_single_item_is_not_parsed_as_a_csv_key_list(vault):
    items, _ = vault
    items["client"] = b"one,key"
    assert Settings(use_keyring=True).allowed_client_keys == ["one,key"]


def test_native_oauth_keyring_reads_only_client(monkeypatch, tmp_path, vault):
    (tmp_path / "opencode").mkdir()
    items, calls = vault
    del items["upstream"]
    monkeypatch.setenv("ZEN_API_KEY", "unsafe\nstale-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "[broken-json")
    settings = Settings(opencode_data_home=tmp_path, use_keyring=True, api_key={"invalid": "key"})
    assert settings.api_key is None
    assert settings.allowed_client_keys == ["local-secret"]
    assert [argv[-1] for argv, _ in calls] == ["client"]


def test_native_oauth_missing_client_does_not_fall_back(monkeypatch, tmp_path, vault):
    (tmp_path / "opencode").mkdir()
    items, calls = vault
    del items["upstream"]
    items["client"] = b""
    monkeypatch.setenv("ZEN_API_KEY", "fallback-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "fallback-client")
    with pytest.raises(ValidationError) as error:
        Settings(opencode_data_home=tmp_path, use_keyring=True)
    assert [argv[-1] for argv, _ in calls] == ["client"]
    assert "fallback-account" not in str(error.value)
    assert "fallback-client" not in str(error.value)


@pytest.mark.parametrize("use_keyring", [False, True])
def test_native_oauth_preserves_client_validation(monkeypatch, tmp_path, vault, use_keyring):
    (tmp_path / "opencode").mkdir()
    items, calls = vault
    items["client"] = b"unsafe\nclient"
    monkeypatch.setenv("ZEN_API_KEY", "unsafe\naccount")
    with pytest.raises(ValidationError) as error:
        Settings(opencode_data_home=tmp_path, use_keyring=use_keyring, allowed_client_keys=["unsafe\nclient"])
    assert "unsafe" not in str(error.value)
    assert [argv[-1] for argv, _ in calls] == (["client"] if use_keyring else [])


def test_native_oauth_without_keyring_ignores_stale_account(monkeypatch, tmp_path):
    (tmp_path / "opencode").mkdir()

    def unexpected(*args, **kwargs):
        pytest.fail("native OAuth with local client keys queried the keyring")

    monkeypatch.setattr(keyring.subprocess, "run", unexpected)
    monkeypatch.setenv("ZEN_API_KEY", "unsafe\naccount")
    settings = Settings(opencode_data_home=tmp_path, use_keyring=False, allowed_client_keys="one,two")
    assert settings.api_key is None
    assert settings.allowed_client_keys == ["one", "two"]


@pytest.mark.parametrize("explicit_profile", [False, True])
def test_native_oauth_reload_keeps_profile_without_exporting_credentials(
    monkeypatch,
    tmp_path,
    vault,
    explicit_profile,
):
    import os

    cli = import_module("zen_free_proxy.__main__")
    (tmp_path / "opencode").mkdir()
    items, calls = vault
    del items["upstream"]
    monkeypatch.setenv("ZEN_API_KEY", "unsafe\nstale-account")
    monkeypatch.setenv("ZEN_PROXY_ALLOWED_CLIENT_KEYS", "[broken-json")
    if not explicit_profile:
        monkeypatch.setenv("ZEN_PROXY_OPENCODE_DATA_HOME", str(tmp_path))
    observed = []

    def run(app, **kwargs):
        assert os.environ["ZEN_API_KEY"] == "unsafe\nstale-account"
        assert os.environ["ZEN_PROXY_ALLOWED_CLIENT_KEYS"] == "[broken-json"
        assert "local-secret" not in os.environ.values()
        items["client"] = b"worker-client"
        get_settings.cache_clear()
        worker = get_settings()
        observed.append((worker.opencode_data_home, worker.api_key, worker.allowed_client_keys))

    monkeypatch.setattr(cli.uvicorn, "run", run)
    cli.main(
        ["--keyring", "--reload"] + (["--opencode-data-home", str(tmp_path)] if explicit_profile else [])
    )
    assert observed == [(tmp_path, None, ["worker-client"])]
    assert [argv[-1] for argv, _ in calls] == ["client", "client"]
