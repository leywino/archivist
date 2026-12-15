from __future__ import annotations

import pytest

from archivist.config import Config, chat_completions_url
from archivist.errors import ConfigError


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://llm.example.org", "https://llm.example.org/v1/chat/completions"),
        ("https://llm.example.org/", "https://llm.example.org/v1/chat/completions"),
        ("https://llm.example.org/v1", "https://llm.example.org/v1/chat/completions"),
        ("https://llm.example.org/v1/", "https://llm.example.org/v1/chat/completions"),
        (
            "https://llm.example.org/v1/chat/completions",
            "https://llm.example.org/v1/chat/completions",
        ),
        ("https://llm.example.org/api", "https://llm.example.org/api/v1/chat/completions"),
        ("", ""),
    ],
)
def test_chat_completions_url_never_double_appends(base: str, expected: str) -> None:
    assert chat_completions_url(base) == expected


def test_missing_required_config_is_fatal_in_strict_mode() -> None:
    with pytest.raises(ConfigError) as exc:
        Config.load(env={}, strict=True)
    message = str(exc.value)
    assert "PB_URL" in message
    assert "FREELLMAPI_API_KEY" in message


def test_non_strict_config_reports_problems() -> None:
    config = Config.load(env={}, strict=False)
    assert config.problems
    assert any("PB_PASSWORD" in problem for problem in config.problems)


def test_model_identifier_is_enforced() -> None:
    env = {
        "PB_URL": "https://pb.example.org",
        "PB_AUTH_EMAIL": "admin@example.org",
        "PB_PASSWORD": "secret",
        "LLM_VPS_URL": "https://llm.example.org",
        "FREELLMAPI_API_KEY": "key",
        "ARCHIVIST_LLM_MODEL": "gpt-4",
    }
    config = Config.load(env=env, strict=False)
    assert any("auto:fastest" in problem for problem in config.problems)


def test_redacted_summary_has_no_secrets(config: Config) -> None:
    summary = config.redacted_summary()
    rendered = repr(summary)
    assert "test-password" not in rendered
    assert "test-key" not in rendered
    assert summary["llm_model"] == "auto:fastest"
