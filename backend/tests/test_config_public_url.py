"""Release 3.6.2 Task 3: UACC_PUBLIC_URL must be a plain https origin. Unset (empty) is allowed and is the default; a
malformed value is left unset with one ERROR log line."""
import logging

import pytest

from uacc.config import Settings

DEFAULT = ""
JOINED = "https://pond.example.comUACC_PUSH_ENABLED=true"


def _settings(value: str) -> Settings:
    return Settings(_env_file=None, public_url=value)


def test_default_is_unset(monkeypatch):
    monkeypatch.delenv("UACC_PUBLIC_URL", raising=False)
    assert Settings(_env_file=None).public_url == ""


@pytest.mark.parametrize("value, expected", [
    ("https://pond.example.com", "https://pond.example.com"),
    ("https://pond.example.com/", "https://pond.example.com"),
    ("https://pond.example:8443", "https://pond.example:8443"),
    ("https://pond.example:8443/", "https://pond.example:8443"),
    ("https://localhost", "https://localhost"),
    ("", ""),
    ("   ", ""),
])
def test_good_values_pass(value, expected, caplog):
    with caplog.at_level(logging.ERROR, logger="uacc.config"):
        assert _settings(value).public_url == expected
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("value", [
    JOINED,
    "https://pond.example/mcp",
    "https://pond.example/?x=1",
    "https://pond.example#frag",
    "https://pond .example",
    "http://pond.example",
    "pond.example",
    "https://user@pond.example",
    "https://pond.example:",
    "https://pond.example:99999",
    "https://-pond.example",
    "https://pond..example",
])
def test_bad_values_are_left_unset(value, caplog):
    with caplog.at_level(logging.ERROR, logger="uacc.config"):
        assert _settings(value).public_url == DEFAULT
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "UACC_PUBLIC_URL" in errors[0].getMessage() and "left unset" in errors[0].getMessage()


def test_joined_line_message_and_truncation(caplog):
    with caplog.at_level(logging.ERROR, logger="uacc.config"):
        _settings(JOINED)
    msg = caplog.records[-1].getMessage()
    assert msg == f'UACC_PUBLIC_URL is not a plain https origin ("{JOINED}"); the public URL is left unset'
    long = "https://" + "a" * 200 + "=x"
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="uacc.config"):
        _settings(long)
    msg = caplog.records[-1].getMessage()
    assert long[:60] in msg and long[:61] not in msg


def test_env_var_is_checked(monkeypatch):
    monkeypatch.setenv("UACC_PUBLIC_URL", JOINED)
    assert Settings(_env_file=None).public_url == DEFAULT
    monkeypatch.setenv("UACC_PUBLIC_URL", "https://pond.example/")
    assert Settings(_env_file=None).public_url == "https://pond.example"


def test_surrounding_whitespace_is_ignored():
    assert Settings(public_url="  https://pond.example.com/ \n").public_url == "https://pond.example.com"


def test_connector_needs_a_public_url(caplog):
    with caplog.at_level(logging.ERROR, logger="uacc.config"):
        s = Settings(_env_file=None, public_url="", connector_enabled=True)
    assert s.connector_enabled is False and "connector stays off" in caplog.text
    assert Settings(_env_file=None, public_url="https://pond.example", connector_enabled=True).connector_enabled
