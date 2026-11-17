from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, TypeAdapter, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .keyring import lookup_credential, validate_credential


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ZEN_PROXY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=1, le=65535)

    use_keyring: bool = False

    # Keep the upstream account credential separate from local client keys.
    api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("api_key", "ZEN_API_KEY"), repr=False
    )

    opencode_binary: str = "opencode"
    bun_binary: str = "bun"
    opencode_data_home: Path | None = None
    request_timeout: float = Field(default=600.0, gt=0, allow_inf_nan=False)
    connect_timeout: float = Field(default=15.0, gt=0, allow_inf_nan=False)
    max_request_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
    max_response_bytes: int = Field(default=32 * 1024 * 1024, gt=0)
    max_concurrent_requests: int = Field(default=4, gt=0)

    allowed_client_keys: Annotated[list[str], NoDecode] = Field(default_factory=list, repr=False)
    catalog_ttl: float = Field(default=900.0, ge=0, allow_inf_nan=False)

    log_level: str = "INFO"

    @model_validator(mode="before")
    @classmethod
    def _ignore_unused_credentials(cls, values: dict) -> dict:
        values = dict(values)
        data_home = values.get("opencode_data_home")
        native_oauth = data_home is not None and (not isinstance(data_home, str) or bool(data_home.strip()))
        use_keyring = TypeAdapter(bool).validate_python(values.get("use_keyring", False))
        if native_oauth or use_keyring:
            values.pop("ZEN_API_KEY", None)
            values["api_key"] = None
        if use_keyring:
            values["allowed_client_keys"] = []
        return values

    @model_validator(mode="after")
    def _resolve_credentials(self) -> Settings:
        if self.use_keyring:
            self.api_key = lookup_credential("upstream") if self.opencode_data_home is None else None
            client = lookup_credential("client")
            self.allowed_client_keys = [client]
        else:
            if self.api_key is not None:
                validate_credential(self.api_key)
            for key in self.allowed_client_keys:
                validate_credential(key)
        if self.api_key is not None and self.api_key in self.allowed_client_keys:
            raise ValueError("Account and client credentials must be different")
        return self

    @field_validator("opencode_data_home", mode="before")
    @classmethod
    def _validate_data_home(cls, value: object) -> Path | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.is_dir() or not (path / "opencode").is_dir():
            raise ValueError("OpenCode data home must be an absolute existing directory containing opencode/")
        return path

    @field_validator("api_key", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("allowed_client_keys", mode="before")
    @classmethod
    def _parse_list(cls, value: object) -> object:
        if isinstance(value, str):
            value = json.loads(value) if value.lstrip().startswith("[") else value.split(",")
        if isinstance(value, list):
            return [
                part.strip() if isinstance(part, str) else part
                for part in value
                if not isinstance(part, str) or part.strip()
            ]
        return value

    @property
    def auth_required(self) -> bool:
        return bool(self.allowed_client_keys)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
