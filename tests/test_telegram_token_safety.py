"""The bot token stays out of the logs, and one message shows that alerts work."""

from __future__ import annotations

import logging
import subprocess

import pytest

from app.notifications.telegram import TelegramNotifier as OlderNotifier
from app.runtime_settings import AppSettings
from app.telegram_notify import ALERTS_ON_KEY, TelegramNotifier, announce_alerts_on

TOKEN = "123456:made-up-token"
SECRET = "made-up-webhook-secret"


def _notifier(kind):
    return kind(AppSettings(telegram_enabled=True, telegram_bot_token=TOKEN, telegram_chat_id="1001"))


def _fails(error):
    def run(command, **kwargs):
        if error == "exit":
            raise subprocess.CalledProcessError(6, command, stderr=f"could not reach {command[-1]}")
        if error == "timeout":
            raise subprocess.TimeoutExpired(command, 17)
        return subprocess.CompletedProcess(command, 0, stdout=f"<html>{command[-1]}</html>", stderr="")

    return run


@pytest.mark.parametrize("kind", [TelegramNotifier, OlderNotifier])
@pytest.mark.parametrize("error", ["exit", "timeout", "unreadable"])
def test_a_failed_send_never_writes_the_token(kind, error, monkeypatch, caplog) -> None:
    monkeypatch.setattr(subprocess, "run", _fails(error))
    notifier = _notifier(kind)
    with caplog.at_level(logging.DEBUG):
        assert notifier.send_text("hello") is False
        assert notifier.get_updates() == []
        assert notifier.delete_webhook() is False
    assert "Telegram notification failed" in caplog.text
    assert TOKEN not in caplog.text and "api.telegram.org" not in caplog.text


@pytest.mark.parametrize("kind", [TelegramNotifier, OlderNotifier])
@pytest.mark.parametrize("error", ["exit", "timeout", "unreadable"])
def test_a_failed_webhook_call_names_neither_token_nor_secret(kind, error, monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "run", _fails(error))
    with pytest.raises(RuntimeError) as caught:
        _notifier(kind).set_webhook("https://example.com/hook", secret_token=SECRET)
    assert TOKEN not in str(caught.value) and SECRET not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize("kind", [TelegramNotifier, OlderNotifier])
def test_a_refused_message_says_why_without_the_token(kind, monkeypatch, caplog) -> None:
    answer = '{"ok": false, "error_code": 400, "description": "Bad Request: chat not found"}'
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0, answer, "")
    )
    assert _notifier(kind).send_text("hello") is False
    assert "400 Bad Request: chat not found" in caplog.text and TOKEN not in caplog.text


class _State(dict):
    def set(self, key, value) -> None:
        self[key] = value


class _Phone:
    def __init__(self, enabled=True, arrives=True) -> None:
        self.enabled, self.arrives, self.sent = enabled, arrives, []

    def send_text(self, message) -> bool:
        self.sent.append(message)
        return self.arrives


def test_alerts_on_is_said_once() -> None:
    phone, state = _Phone(), _State()
    assert announce_alerts_on(phone, state) is True
    assert announce_alerts_on(phone, state) is False
    assert len(phone.sent) == 1 and state[ALERTS_ON_KEY]


def test_alerts_on_is_tried_again_after_a_failed_send_and_silent_when_off() -> None:
    state = _State()
    assert announce_alerts_on(_Phone(arrives=False), state) is False and not state
    assert announce_alerts_on(_Phone(), state) is True
    off = _Phone(enabled=False)
    assert announce_alerts_on(off, _State()) is False and off.sent == []
