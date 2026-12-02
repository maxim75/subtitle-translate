"""Settings resolution: CLI flag > environment variable > config file > default.

Config file (TOML, all keys optional)::

    base_url = "https://openrouter.ai/api/v1"   # any OpenAI-compatible endpoint
    api_key = "sk-or-..."
    model = "anthropic/claude-sonnet-5.5"
    batch_size = 40
    context = 5
    jobs = 4
    max_line_length = 42

Location: ``%APPDATA%\\subtitle-translate\\config.toml`` on Windows,
``$XDG_CONFIG_HOME/subtitle-translate/config.toml`` (default ``~/.config``)
elsewhere, or the path given with ``--config``.
"""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from subtitle_translate.translate.openai_compatible import DEFAULT_BASE_URL
from subtitle_translate.wrap import DEFAULT_MAX_LINE_LENGTH

APP_NAME = "subtitle-translate"
DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"

#: Setting name -> environment variable that applies to every endpoint.
ENV_VARS = {
    "api_key": "SUBTITLE_TRANSLATE_API_KEY",
    "model": "SUBTITLE_TRANSLATE_MODEL",
    "base_url": "SUBTITLE_TRANSLATE_BASE_URL",
}

#: Provider-specific API key variables, used only when ``base_url`` points at
#: that provider's host, so a key is never sent to a different service.
PROVIDER_KEY_VARS = {
    "openrouter.ai": "OPENROUTER_API_KEY",
    "api.openai.com": "OPENAI_API_KEY",
}

#: Hosts that always need an API key. Other endpoints (Ollama, LM Studio,
#: vLLM, ...) are allowed to run without one.
KEY_REQUIRED_HOSTS = frozenset(PROVIDER_KEY_VARS)


def endpoint_host(base_url: str) -> str:
    """``https://openrouter.ai/api/v1`` → ``openrouter.ai``; keeps a non-default port."""
    parsed = urlparse(base_url)
    return (parsed.netloc or base_url).lower()


def is_openrouter(base_url: str) -> bool:
    return urlparse(base_url).hostname == "openrouter.ai"


class ConfigError(Exception):
    """Configuration is missing or invalid."""


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    api_key: str | None = None
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    batch_size: int = Field(default=40, ge=1)
    context: int = Field(default=5, ge=0)
    jobs: int = Field(default=4, ge=1, le=32)
    max_line_length: int = Field(default=DEFAULT_MAX_LINE_LENGTH, ge=10)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"must be an http(s) URL such as https://api.openai.com/v1, got {value!r}")
        return value

    @property
    def host(self) -> str:
        return endpoint_host(self.base_url)

    def require_api_key(self) -> str | None:
        """The API key, or ``None`` for an endpoint that may work without one."""
        if self.api_key:
            return self.api_key
        hostname = urlparse(self.base_url).hostname or ""
        if hostname not in KEY_REQUIRED_HOSTS:
            return None
        hint = f"set {ENV_VARS['api_key']}"
        if var := PROVIDER_KEY_VARS.get(hostname):
            hint = f"set {var} or {ENV_VARS['api_key']}"
        raise ConfigError(
            f"no API key for {self.host}: pass --api-key, {hint}, "
            f"or add api_key to {default_config_path()}"
        )


def default_config_path(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else home
    if platform == "win32":
        base = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
    else:
        base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else home / ".config"
    return base / APP_NAME / "config.toml"


def _read_file(path: Path, required: bool) -> dict[str, Any]:
    if not path.is_file():
        if required:
            raise ConfigError(f"config file not found: {path}")
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML in {path}: {e}") from None
    unknown = set(data) - set(Settings.model_fields)
    if unknown:
        raise ConfigError(
            f"unknown setting(s) in {path}: {', '.join(sorted(unknown))}; "
            f"valid: {', '.join(Settings.model_fields)}"
        )
    return data


def load_settings(
    cli: Mapping[str, Any] | None = None,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Merge all sources. ``None`` CLI values mean "not given"."""
    env = os.environ if env is None else env
    path = config_path or default_config_path(env)
    values: dict[str, Any] = _read_file(path, required=config_path is not None)
    for name, var in ENV_VARS.items():
        if env.get(var):
            values[name] = env[var]
    cli_values = {k: v for k, v in (cli or {}).items() if v is not None}
    values.update(cli_values)

    base_url = values.get("base_url", DEFAULT_BASE_URL)
    # A provider's own key variable beats the config file, like any env var,
    # but only for that provider's host.
    provider_var = PROVIDER_KEY_VARS.get(urlparse(base_url).hostname or "")
    if (
        "api_key" not in cli_values
        and not env.get(ENV_VARS["api_key"])
        and provider_var
        and env.get(provider_var)
    ):
        values["api_key"] = env[provider_var]
    if "model" not in values and not is_openrouter(base_url):
        raise ConfigError(
            f"no model for {endpoint_host(base_url)}: the default {DEFAULT_MODEL!r} is an OpenRouter id; "
            f"pass --model, set {ENV_VARS['model']}, or add model to {path}"
        )
    try:
        return Settings(**values)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())
        raise ConfigError(f"invalid settings ({problems})") from None
