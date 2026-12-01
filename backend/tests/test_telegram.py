import asyncio
import io
import json

import pytest

from app.config import settings
from app.database import connect
from app.dispatcher import Dispatcher
from app.telegram import notify_pi
from conftest import make_task


@pytest.mark.parametrize("accepted", [True, False])
def test_human_hold_notifies_once_even_if_delivery_fails(client, agent, tmp_path, monkeypatch, caplog, accepted):
    task = make_task(client, agent, title="Проверка документации")
    credentials = tmp_path / "telegram.json"
    credentials.write_text(json.dumps({"botToken": "1:test", "chatId": 123}), encoding="utf-8")
    monkeypatch.setattr(settings, "telegram_credentials_file", credentials)
    messages = []

    def telegram(request, timeout):
        payload = json.loads(request.data)
        assert payload["chat_id"] == "123"
        messages.append(payload["text"])
        return io.BytesIO(json.dumps({"ok": accepted}).encode("utf-8"))

    monkeypatch.setattr("app.telegram.urlopen", telegram)

    async def hold():
        dispatcher = Dispatcher()
        for _ in range(2):
            await dispatcher._hold(task["id"], 1, "Бюджет исчерпан.")
        await asyncio.gather(*dispatcher.pending)

    asyncio.run(hold())
    message, = messages
    assert f"задача #{task['id']}" in message
    assert "Проверка документации" in message
    assert "Бюджет исчерпан." in message
    assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "needs_human"
    assert ("Telegram notification failed" in caplog.text) == (not accepted)


def test_notify_pi_sends_reason_and_link(client, agent, tmp_path, monkeypatch):
    task = make_task(client, agent, title="Pi PR")
    with connect() as conn:
        conn.execute("UPDATE tasks SET external_issue_key=? WHERE id=?", ("ZEL-1", task["id"]))
    credentials = tmp_path / "telegram-pi.json"
    credentials.write_text(json.dumps({"botToken": "1:test", "chatId": 123}), encoding="utf-8")
    monkeypatch.setattr(settings, "telegram_credentials_file", credentials)
    messages = []

    def telegram(request, timeout):
        payload = json.loads(request.data)
        assert payload["chat_id"] == "123"
        messages.append(payload["text"])
        return io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr("app.telegram.urlopen", telegram)
    asyncio.run(notify_pi(task["id"], "pi_pr_ready", reason="Проверьте изменения",
                          link="https://github.com/owner/repo/pull/1"))
    message, = messages
    assert "Pi" in message
    assert f"задача #{task['id']}" in message
    assert "ZEL-1" in message
    assert "Pi PR" in message
    assert "Проверьте изменения" in message
    assert "https://github.com/owner/repo/pull/1" in message


def test_notify_pi_swallows_send_failure(client, agent, tmp_path, monkeypatch, caplog):
    task = make_task(client, agent, title="Pi failure")
    credentials = tmp_path / "telegram-pi.json"
    credentials.write_text(json.dumps({"botToken": "1:test", "chatId": 123}), encoding="utf-8")
    monkeypatch.setattr(settings, "telegram_credentials_file", credentials)

    def telegram(request, timeout):
        raise OSError("telegram network down")

    monkeypatch.setattr("app.telegram.urlopen", telegram)
    asyncio.run(notify_pi(task["id"], "operator", reason="usage limit"))
    assert "Telegram Pi notification failed" in caplog.text


def test_notify_pi_ignores_missing_credentials_and_unknown_event(client, agent, monkeypatch):
    task = make_task(client, agent, title="Pi noop")
    monkeypatch.setattr(settings, "telegram_credentials_file", None)
    asyncio.run(notify_pi(task["id"], "operator"))
    asyncio.run(notify_pi(task["id"], "unknown"))
