from __future__ import annotations

import pytest
from pydantic import ValidationError

from zen_free_proxy.__main__ import _env_for, build_parser, overrides_from
from zen_free_proxy.config import Settings


def parse(*argv: str):
    return build_parser().parse_args(argv)


class TestParser:
    def test_host_and_port(self):
        args = parse("--host", "127.0.0.1", "--port", "9999")
        assert overrides_from(args) == {"host": "127.0.0.1", "port": 9999}

    def test_port_must_be_a_number(self):
        with pytest.raises(SystemExit):
            parse("--port", "not-a-port")

    def test_empty_client_keys_are_not_an_authentication_key(self):
        assert overrides_from(parse("--allowed-client-keys", "")) == {"allowed_client_keys": ""}
        assert overrides_from(parse("--allowed-client-keys", "a, b")) == {"allowed_client_keys": "a, b"}

    def test_log_level_is_validated(self):
        assert overrides_from(parse("--log-level", "debug")) == {"log_level": "debug"}
        with pytest.raises(SystemExit):
            parse("--log-level", "shout")

    @pytest.mark.parametrize("name", ["opencode", "bun"])
    def test_binary_path_is_one_argument_and_survives_reload(self, monkeypatch, name):
        binary = f"/opt/native tools/{name};echo unexpected"
        overrides = overrides_from(parse(f"--{name}-binary", binary))
        settings = Settings(**overrides)
        for key, value in _env_for(overrides).items():
            monkeypatch.setenv(key, value)
        assert getattr(settings, f"{name}_binary") == binary
        assert getattr(Settings(_env_file=None), f"{name}_binary") == binary


class TestPrecedence:
    def test_cli_beats_env(self, monkeypatch):
        monkeypatch.setenv("ZEN_PROXY_PORT", "1111")
        monkeypatch.setenv("ZEN_PROXY_HOST", "10.0.0.1")
        settings = Settings(**overrides_from(parse("--host", "127.0.0.1", "--port", "2222")))
        assert settings.host == "127.0.0.1"
        assert settings.port == 2222

    def test_env_used_when_cli_silent(self, monkeypatch):
        monkeypatch.setenv("ZEN_PROXY_PORT", "1111")
        assert Settings(**overrides_from(parse())).port == 1111

    def test_api_key_from_cli_and_env(self, monkeypatch):
        assert Settings(**overrides_from(parse("--api-key", "sk-cli"))).api_key == "sk-cli"
        monkeypatch.setenv("ZEN_API_KEY", "sk-env")
        assert Settings(**overrides_from(parse())).api_key == "sk-env"
        assert Settings(**overrides_from(parse("--api-key", "sk-cli"))).api_key == "sk-cli"

    def test_blank_api_key_becomes_anonymous(self):
        assert Settings(api_key="").api_key is None
        overrides = overrides_from(parse("--api-key", ""))
        assert overrides == {"api_key": ""}
        assert Settings(**overrides).api_key is None

    def test_allowed_client_keys_split(self):
        settings = Settings(**overrides_from(parse("--allowed-client-keys", "a, b ,c")))
        assert settings.allowed_client_keys == ["a", "b", "c"]
        assert settings.auth_required is True

    def test_env_handoff_for_reload_subprocess(self):
        env = _env_for(overrides_from(parse("--host", "127.0.0.1", "--port", "2222", "--api-key", "sk-x")))
        assert env == {"ZEN_PROXY_HOST": "127.0.0.1", "ZEN_PROXY_PORT": "2222", "ZEN_API_KEY": "sk-x"}


@pytest.mark.parametrize("raw", [" a, ,b,", '[" a", "", " ", "b"]'])
def test_client_keys_accept_csv_and_json_from_environment(monkeypatch, raw):
    field = "allowed_client_keys"
    monkeypatch.setenv("ZEN_PROXY_" + field.upper(), raw)
    settings = Settings(_env_file=None)
    assert getattr(settings, field) == ["a", "b"]


@pytest.mark.parametrize("raw", ["", " , ", '["", " "]'])
def test_empty_lists_never_enable_authentication(raw):
    settings = Settings(allowed_client_keys=raw)
    assert settings.allowed_client_keys == []
    assert not settings.auth_required


def test_reload_handoff_preserves_lists_and_blank_api_key(monkeypatch):
    overrides = overrides_from(
        parse(
            "--allowed-client-keys",
            '["a,b", "c"]',
            "--api-key",
            "",
        )
    )
    settings = Settings(**overrides)
    env = _env_for({key: getattr(settings, key) for key in overrides})
    monkeypatch.setenv("ZEN_API_KEY", "old")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    reloaded = Settings(_env_file=None)
    assert reloaded.allowed_client_keys == ["a,b", "c"]
    assert reloaded.api_key is None


@pytest.mark.parametrize("raw", ['["unterminated"', "[1]", '["a", null]'])
def test_invalid_client_key_lists_are_rejected(raw):
    with pytest.raises(ValidationError):
        Settings(allowed_client_keys=raw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("port", 0),
        ("port", 65536),
        ("request_timeout", 0),
        ("connect_timeout", -1),
        ("request_timeout", float("inf")),
        ("catalog_ttl", float("nan")),
        ("catalog_ttl", -1),
        ("max_request_bytes", 0),
        ("max_response_bytes", -1),
        ("max_concurrent_requests", 0),
    ],
)
def test_invalid_resource_limits_are_rejected(field, value):
    with pytest.raises(ValidationError):
        Settings(**{field: value})


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_blank_native_data_home_preserves_api_key_mode(raw):
    settings = Settings(opencode_data_home=raw, api_key="account")
    assert settings.opencode_data_home is None
    assert settings.api_key == "account"


@pytest.mark.parametrize("kind", ["relative", "missing", "file", "empty", "app-directory"])
def test_native_data_home_rejects_wrong_profiles(monkeypatch, tmp_path, kind):
    (tmp_path / "opencode").mkdir()
    (tmp_path / "file").write_text("not a directory")
    (tmp_path / "empty").mkdir()
    path = {
        "relative": ".",
        "missing": tmp_path / "missing",
        "file": tmp_path / "file",
        "empty": tmp_path / "empty",
        "app-directory": tmp_path / "opencode",
    }[kind]
    with pytest.raises(ValidationError):
        Settings(opencode_data_home=path)


def test_native_data_home_expands_home_before_selecting_auth(monkeypatch, tmp_path):
    (tmp_path / "opencode").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZEN_PROXY_OPENCODE_DATA_HOME", "~")
    monkeypatch.setenv("ZEN_API_KEY", "unsafe\nstale-account")
    settings = Settings()
    assert settings.opencode_data_home == tmp_path
    assert settings.api_key is None


@pytest.mark.parametrize("profile_source", ["cli", "env", "dotenv"])
def test_explicit_api_key_conflicts_with_native_profile_before_keyring(
    monkeypatch,
    tmp_path,
    capsys,
    profile_source,
):
    from zen_free_proxy import keyring
    from zen_free_proxy.__main__ import main

    (tmp_path / "opencode").mkdir()
    args = ["--api-key", "sensitive-argument"]
    if profile_source == "cli":
        args += ["--opencode-data-home", str(tmp_path)]
    elif profile_source == "env":
        monkeypatch.setenv("ZEN_PROXY_OPENCODE_DATA_HOME", str(tmp_path))
    else:
        (tmp_path / ".env").write_text(f"ZEN_PROXY_OPENCODE_DATA_HOME={tmp_path}\n")
    monkeypatch.setenv("ZEN_PROXY_USE_KEYRING", "1")

    def unexpected(*args, **kwargs):
        pytest.fail("conflicting API key queried the keyring")

    monkeypatch.setattr(keyring.subprocess, "run", unexpected)
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "--api-key cannot be combined with an OpenCode OAuth data home" in message
    assert "sensitive-argument" not in message
