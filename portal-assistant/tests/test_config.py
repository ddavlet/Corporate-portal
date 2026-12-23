import pytest

from portal_assistant.config import ALLOWED_HOSTS, ConfigError, load_config

ENV = {
    "PORTAL_ASSISTANT_TELEGRAM_BOT_TOKEN": "fake-telegram-token",
    "PORTAL_ASSISTANT_OWNER_TELEGRAM_ID": "1001",
    "PORTAL_ASSISTANT_ANTHROPIC_API_KEY": "fake-anthropic-key",
    "PORTAL_ASSISTANT_POSTGRES_MCP_USER": "assistant",
    "PORTAL_ASSISTANT_POSTGRES_MCP_PASSWORD": "fake-sql-password",
}


@pytest.mark.parametrize("name", sorted(ENV))
@pytest.mark.parametrize("value", [None, "", "  "])
def test_missing_variable_is_named(name, value):
    env = {**ENV, name: value or ""}
    if value is None:
        del env[name]
    with pytest.raises(ConfigError) as error:
        load_config(env)
    assert name in str(error.value)
    for secret in ENV.values():
        assert secret not in str(error.value)


@pytest.mark.parametrize("owner", ["-1001", "abc", "0", "10.5"])
def test_owner_must_be_a_private_chat_id(owner):
    with pytest.raises(ConfigError):
        load_config({**ENV, "PORTAL_ASSISTANT_OWNER_TELEGRAM_ID": owner})


def test_defaults_and_overrides():
    config = load_config(ENV)
    assert (config.owner_id, config.model, config.effort) == (1001, "claude-opus-5-6", "medium")
    assert load_config({**ENV, "PORTAL_ASSISTANT_EFFORT": "high"}).effort == "high"
    with pytest.raises(ConfigError):
        load_config({**ENV, "PORTAL_ASSISTANT_EFFORT": "maximum"})


def test_repr_hides_secrets():
    env = {**ENV, "PORTAL_ASSISTANT_ELEVENLABS_API_KEY": "fake-speech-key"}
    text = repr(load_config(env))
    for value in env.values():
        assert value not in text


def test_key_of_speech_recognition_is_optional_and_secret():
    assert load_config(ENV).elevenlabs_api_key == ""
    config = load_config({**ENV, "PORTAL_ASSISTANT_ELEVENLABS_API_KEY": "fake-speech-key"})
    assert "fake-speech-key" in config.secrets


def test_allowed_hosts_are_exact():
    assert ALLOWED_HOSTS == {
        "api.telegram.org",
        "api.anthropic.com",
        "app.kolberg.uz",
        "postgres-mcp.kolberg.uz",
        "postgres-mcp-tg.kolberg.uz",
        "postgres-mcp-invest.kolberg.uz",
    }


def test_key_of_the_portal_is_not_used():
    env = {name: value for name, value in ENV.items() if name != "PORTAL_ASSISTANT_ANTHROPIC_API_KEY"}
    with pytest.raises(ConfigError, match="PORTAL_ASSISTANT_ANTHROPIC_API_KEY"):
        load_config({**env, "ANTHROPIC_API_KEY": "fake-key-of-the-portal"})
