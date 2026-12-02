from pathlib import Path

import pytest

from subtitle_translate.config import (
    DEFAULT_MODEL,
    ConfigError,
    Settings,
    default_config_path,
    load_settings,
)


def config_home(path):
    """Env that points the default config location at ``path`` on every platform."""
    return {"XDG_CONFIG_HOME": str(path), "APPDATA": str(path)}


@pytest.fixture
def config_file(tmp_path):
    def write(text):
        path = tmp_path / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path

    return write


def test_defaults_without_any_source(tmp_path):
    s = load_settings(env=config_home(tmp_path))
    assert s == Settings()
    assert s.model == DEFAULT_MODEL == "anthropic/claude-sonnet-5.5"
    assert (s.batch_size, s.context, s.max_line_length, s.jobs) == (40, 5, 42, 4)
    assert s.base_url == "https://openrouter.ai/api/v1"


def test_precedence_flag_over_env_over_file(config_file):
    path = config_file('api_key = "from-file"\nmodel = "file/model"\nbatch_size = 10\n')
    env = {"OPENROUTER_API_KEY": "from-env", "SUBTITLE_TRANSLATE_MODEL": "env/model"}
    s = load_settings(cli={"model": "flag/model", "api_key": None}, config_path=path, env=env)
    assert s.model == "flag/model"
    assert s.api_key == "from-env"
    assert s.batch_size == 10


def test_file_used_when_no_flag_or_env(config_file):
    path = config_file('api_key = "from-file"\nmax_line_length = 37\n')
    s = load_settings(config_path=path, env={})
    assert (s.api_key, s.max_line_length) == ("from-file", 37)


def test_default_location_is_read(tmp_path):
    cfg = tmp_path / "subtitle-translate" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x/y"\n', encoding="utf-8")
    assert load_settings(env=config_home(tmp_path)).model == "x/y"


def test_empty_env_values_are_ignored(tmp_path):
    s = load_settings(env={**config_home(tmp_path), "SUBTITLE_TRANSLATE_MODEL": ""})
    assert s.model == DEFAULT_MODEL


@pytest.mark.parametrize(
    ("platform", "env", "expected"),
    [
        ("win32", {"APPDATA": r"C:\Users\me\AppData\Roaming"},
         Path(r"C:\Users\me\AppData\Roaming") / "subtitle-translate" / "config.toml"),
        ("win32", {}, Path("/home/me/AppData/Roaming/subtitle-translate/config.toml")),
        ("linux", {"XDG_CONFIG_HOME": "/xdg"}, Path("/xdg/subtitle-translate/config.toml")),
        ("linux", {}, Path("/home/me/.config/subtitle-translate/config.toml")),
        ("darwin", {}, Path("/home/me/.config/subtitle-translate/config.toml")),
    ],
)
def test_default_config_path_per_platform(platform, env, expected):
    assert default_config_path(env=env, platform=platform, home=Path("/home/me")) == expected


def test_explicit_config_must_exist(tmp_path):
    with pytest.raises(ConfigError, match="config file not found"):
        load_settings(config_path=tmp_path / "missing.toml", env={})


def test_invalid_toml(config_file):
    path = config_file("model = \n")
    with pytest.raises(ConfigError, match=r"invalid TOML in .*config\.toml"):
        load_settings(config_path=path, env={})


def test_unknown_key_is_reported(config_file):
    path = config_file('modle = "typo"\n')
    with pytest.raises(ConfigError, match=r"unknown setting.*modle.*valid: api_key"):
        load_settings(config_path=path, env={})


@pytest.mark.parametrize(
    ("cli", "match"),
    [
        ({"batch_size": 0}, "batch_size"),
        ({"context": -1}, "context"),
        ({"jobs": 0}, "jobs"),
        ({"jobs": 33}, "jobs"),
        ({"max_line_length": 5}, "max_line_length"),
    ],
)
def test_invalid_values(cli, match, tmp_path):
    with pytest.raises(ConfigError, match=f"invalid settings.*{match}"):
        load_settings(cli=cli, env=config_home(tmp_path))


def test_wrong_type_in_file(config_file):
    path = config_file('batch_size = "many"\n')
    with pytest.raises(ConfigError, match="batch_size"):
        load_settings(config_path=path, env={})


def test_require_api_key():
    assert Settings(api_key="k").require_api_key() == "k"
    pattern = r"no API key for openrouter\.ai.*--api-key.*OPENROUTER_API_KEY.*config\.toml"
    with pytest.raises(ConfigError, match=pattern):
        Settings().require_api_key()
    with pytest.raises(ConfigError, match=r"no API key for api\.openai\.com.*OPENAI_API_KEY"):
        Settings(base_url="https://api.openai.com/v1", model="gpt-5").require_api_key()


@pytest.mark.parametrize(
    "base_url", ["http://localhost:11434/v1", "http://127.0.0.1:1234/v1", "https://api.groq.com/openai/v1"]
)
def test_api_key_optional_for_other_endpoints(base_url):
    assert Settings(base_url=base_url, model="m").require_api_key() is None


def test_base_url_precedence_flag_over_env_over_file(config_file):
    path = config_file('base_url = "http://file:1/v1"\nmodel = "m"\n')
    env = {"SUBTITLE_TRANSLATE_BASE_URL": "http://env:2/v1"}
    assert load_settings(config_path=path, env={}).base_url == "http://file:1/v1"
    assert load_settings(config_path=path, env=env).base_url == "http://env:2/v1"
    assert load_settings(cli={"base_url": "http://flag:3/v1"}, config_path=path, env=env).base_url == "http://flag:3/v1"


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://openrouter.ai/api/v1", "or-key"),
        ("https://api.openai.com/v1", "oa-key"),
        ("https://api.groq.com/openai/v1", None),  # neither provider key leaks to another host
        ("http://localhost:11434/v1", None),
    ],
)
def test_provider_keys_only_go_to_their_own_host(tmp_path, base_url, expected):
    env = {**config_home(tmp_path), "OPENROUTER_API_KEY": "or-key", "OPENAI_API_KEY": "oa-key"}
    s = load_settings(cli={"base_url": base_url, "model": "m"}, env=env)
    assert s.api_key == expected


def test_generic_key_variable_beats_provider_variable(tmp_path):
    env = {**config_home(tmp_path), "OPENROUTER_API_KEY": "or-key", "SUBTITLE_TRANSLATE_API_KEY": "generic"}
    assert load_settings(env=env).api_key == "generic"


def test_provider_variable_beats_config_file(config_file):
    path = config_file('api_key = "from-file"\n')
    assert load_settings(config_path=path, env={"OPENROUTER_API_KEY": "from-env"}).api_key == "from-env"


def test_model_required_for_other_endpoints(tmp_path):
    env = {**config_home(tmp_path), "SUBTITLE_TRANSLATE_BASE_URL": "http://localhost:11434/v1"}
    with pytest.raises(ConfigError, match=r"no model for localhost:11434.*--model.*SUBTITLE_TRANSLATE_MODEL"):
        load_settings(env=env)
    assert load_settings(cli={"model": "llama3.2"}, env=env).model == "llama3.2"


@pytest.mark.parametrize("base_url", ["localhost:11434/v1", "ftp://x/v1", "https://"])
def test_base_url_must_be_http(tmp_path, base_url):
    with pytest.raises(ConfigError, match=r"invalid settings.*base_url.*http"):
        load_settings(cli={"base_url": base_url, "model": "m"}, env=config_home(tmp_path))
