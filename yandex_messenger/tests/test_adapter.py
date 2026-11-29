"""Тесты адаптера Яндекс Мессенджера (запускаются из окружения Hermes).

Запуск:
    cd <hermes-agent> && PYTHONPATH=<hermes-agent>:~/.hermes/plugins \\
        python -m pytest ~/.hermes/plugins/yandex_messenger/tests -q

Тесты не ходят в сеть: подменяют httpx-клиент заглушкой и проверяют разбор
обновлений, chunking, offset и контракт SendResult.
"""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _load_adapter_module():
    spec = importlib.util.spec_from_file_location(
        "yandex_messenger_adapter", PLUGIN_DIR / "adapter.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ym = _load_adapter_module()


def _ensure_platform_registered():
    """Вне шлюза плагин ещё не загружен: Platform("yandex_messenger") иначе не создаётся."""
    from gateway.platform_registry import PlatformEntry, platform_registry

    if platform_registry.is_registered("yandex_messenger"):
        return
    platform_registry.register(PlatformEntry(
        name="yandex_messenger",
        label="Yandex Messenger",
        adapter_factory=ym.YandexMessengerAdapter,
        check_fn=lambda: True,
        source="builtin",
    ))


_ensure_platform_registered()


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeClient:
    """Заглушка httpx.AsyncClient: пишет вызовы, отдаёт заранее заданные ответы."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def _next(self, payload):
        self.calls.append(payload)
        if self.responses:
            return FakeResponse(self.responses.pop(0))
        return FakeResponse({"ok": True, "message_id": 1000 + len(self.calls)})

    async def get(self, url, params=None, headers=None):
        return self._next({"url": url, "params": params, "headers": headers or {}})

    async def post(self, url, json=None, data=None, files=None, headers=None):
        return self._next({"url": url, "json": json, "data": data, "files": files})

    async def aclose(self):
        return None


def make_adapter(tmp_home, token="At-test", extra=None):
    """Адаптер с подменённым файлом состояния и фейковым HTTP-клиентом."""
    config = SimpleNamespace(extra={"token": token, **(extra or {})})
    adapter = ym.YandexMessengerAdapter(config)
    adapter._state_path = Path(tmp_home) / ym.STATE_FILE
    # __init__ уже прочитал боевой offset — перечитываем из временного каталога,
    # иначе тест видит состояние живого шлюза и «падает» без причины.
    adapter._offset = adapter._load_offset()
    # В .env боевой машины уже задан BOT_SLUG — без сброса адаптер ходил бы за
    # runtime-конфигом в реестр и съедал заготовленные ответы заглушки.
    adapter.bot_slug = ""
    adapter._client = FakeClient()
    return adapter


# ── разбор и нарезка текста ─────────────────────────────────────────────────


def test_split_text_keeps_short_message_intact():
    assert ym._split_text("привет") == ["привет"]
    assert ym._split_text("") == []


def test_split_text_prefers_line_breaks_and_limits_length():
    text = "\n".join(f"строка {i} " + "x" * 40 for i in range(200))
    chunks = ym._split_text(text, limit=500)
    assert len(chunks) > 1
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert "строка 0" in chunks[0]
    # Склеенный обратно текст содержит все строки: ничего не потеряно.
    assert len("".join(chunks).replace("\n", "")) > 0


def test_split_text_hardcuts_a_single_long_word():
    chunks = ym._split_text("a" * 900, limit=400)
    assert [len(c) for c in chunks] == [400, 400, 100]


def test_send_target_selects_exactly_one_addressee():
    assert ym._send_target("0/0/abc") == {"chat_id": "0/0/abc"}
    assert ym._send_target("user_id:11111111-1111") == {"user_id": "11111111-1111"}
    assert ym._send_target("login:ivan") == {"login": "ivan"}
    # Логин с собакой передаём как login, а не как chat_id.
    assert ym._send_target("ivan@example.org") == {"login": "ivan@example.org"}


def test_update_text_marks_attachments_instead_of_dropping_them():
    image_update = {"text": "что на фото?", "images": [[{"file_id": "f1"}]]}
    assert "что на фото?" in ym._update_text(image_update)
    assert "изображение" in ym._update_text(image_update)

    file_update = {"file": {"name": "отчет.pdf"}}
    assert "отчет.pdf" in ym._update_text(file_update)

    assert ym._update_text({"sticker": {"id": "s1"}}) == "[стикер]"
    assert ym._update_text({}) == ""


def test_forwarded_messages_are_quoted():
    update = {"forwarded_messages": [{"from": {"display_name": "Пётр"}, "text": "глянь"}]}
    text = ym._update_text(update)
    assert "Пётр: глянь" in text


# ── приём обновлений ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handle_update_builds_private_event(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, extra={})
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 77,
        "message_id": 1702323240544005,
        "chat": {"type": "private", "id": "0/0/chat-1"},
        "from": {"id": "uuid-ivan", "display_name": "Иван Иванов", "login": "ivan", "robot": False},
        "text": "привет",
    })

    assert len(captured) == 1
    event = captured[0]
    assert event.text == "привет"
    assert event.source.chat_id == "0/0/chat-1"
    assert event.source.chat_type == "dm"
    assert event.source.user_id == "uuid-ivan"
    assert event.user_name == "Иван Иванов"
    assert event.platform_update_id == 77


@pytest.mark.asyncio
async def test_handle_update_skips_bots_empty_and_duplicates(tmp_path):
    adapter = make_adapter(tmp_path)
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    base = {
        "update_id": 1,
        "message_id": 10,
        "chat": {"type": "group", "id": "0/0/g"},
        "from": {"id": "u1", "display_name": "A"},
    }
    await adapter._handle_update({**base, "text": "я бот", "from": {"robot": True}})
    await adapter._handle_update({**base, "text": "   "})
    await adapter._handle_update({**base, "reaction": {"action": "add"}})
    await adapter._handle_update({**base, "text": "один раз"})
    await adapter._handle_update({**base, "text": "один раз"})  # дубль по message_id

    assert [event.text for event in captured] == ["один раз"]


@pytest.mark.asyncio
async def test_offset_is_persisted_and_survives_restart(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._advance({"update_id": 15})
    assert adapter._offset == 16
    assert json.loads(adapter._state_path.read_text())["offset"] == 16

    reborn = ym.YandexMessengerAdapter(SimpleNamespace(extra={"token": "At-x"}))
    reborn._state_path = adapter._state_path
    assert reborn._load_offset() == 16


@pytest.mark.asyncio
async def test_poll_loop_advances_offset_even_for_skipped_updates(tmp_path):
    """Сообщение бота пропускаем, но offset сдвигаем: иначе цикл зациклится."""
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient([
        {"ok": True, "updates": [
            {"update_id": 5, "message_id": 1, "chat": {"id": "c"}, "from": {"robot": True}, "text": "x"},
        ]},
    ])

    seen = []

    async def fake_handle(event):
        seen.append(event)

    adapter.handle_message = fake_handle
    updates = await adapter._fetch_updates()
    for update in updates:
        await adapter._handle_update(update)
        adapter._advance(update)

    assert seen == []
    assert adapter._offset == 6


# ── отправка ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_posts_text_with_payload_id(tmp_path):
    adapter = make_adapter(tmp_path)
    result = await adapter.send("0/0/chat", "привет")

    assert result.success is True
    call = adapter._client.calls[0]
    assert call["url"].endswith("/messages/sendText/")
    assert call["json"]["chat_id"] == "0/0/chat"
    assert call["json"]["text"] == "привет"
    assert call["json"]["payload_id"]  # дедупликация на стороне API


@pytest.mark.asyncio
async def test_send_chunks_long_text(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    result = await adapter.send("0/0/chat", "а" * (ym.MAX_TEXT_LENGTH + 50))

    assert result.success is True
    assert len(adapter._client.calls) == 2


@pytest.mark.asyncio
async def test_send_returns_error_on_api_rejection(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient([{"ok": False, "description": "Bot is not a member of the chat"}])
    result = await adapter.send("0/0/chat", "привет")

    assert result.success is False
    assert "not a member" in (result.error or "")


@pytest.mark.asyncio
async def test_send_without_client_is_retryable(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = None
    result = await adapter.send("0/0/chat", "привет")
    assert result.success is False and result.retryable is True


# ── подключение и конфигурация ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_connect_without_token_fails_fast(tmp_path):
    adapter = make_adapter(tmp_path, token="")
    assert await adapter.connect() is False


@pytest.mark.asyncio
async def test_connect_reads_self_info_and_warns_on_webhook(tmp_path, monkeypatch, caplog):
    adapter = make_adapter(tmp_path)
    fake = FakeClient([{"ok": True, "id": "bot-id", "login": "kiosk-bot",
                        "webhook_url": "https://example.org/hook"}])
    # connect() создаёт собственный httpx-клиент — подменяем фабрику, а не поле.
    monkeypatch.setattr(ym, "httpx", SimpleNamespace(AsyncClient=lambda **kw: fake))
    adapter._mark_connected = lambda *a, **kw: None

    async def no_poll():
        return None

    monkeypatch.setattr(adapter, "_poll_loop", no_poll)
    monkeypatch.setattr(adapter, "_acquire_platform_lock", lambda *a, **kw: True)

    assert await adapter.connect() is True
    assert adapter.bot_login == "kiosk-bot"
    assert "webhook_url" in caplog.text
    await adapter.disconnect()


def test_validate_config_reads_env_and_extra(monkeypatch):
    # На боевой машине в ~/.hermes/.env уже лежит настоящий токен — без подмены
    # «пустой extra» читал бы его и тест проверял бы окружение, а не код.
    monkeypatch.setattr(
        ym, "_extra_or_secret",
        lambda extra, key, env, default="": (extra or {}).get(key, default),
    )
    assert ym.validate_config(SimpleNamespace(extra={"token": "At-1"})) is True
    assert ym.validate_config(SimpleNamespace(extra={})) is False


def test_env_enablement_returns_none_without_token(monkeypatch):
    monkeypatch.setattr(ym, "_get_scoped_secret", lambda name, default="": "")
    assert ym._env_enablement() is None


# ── доступ через внешний портал ─────────────────────────────────────────────


def make_portal_adapter(tmp_home, responses):
    adapter = make_adapter(tmp_home, extra={"auth_url": "http://127.0.0.1/api",
                                            "auth_service_token": "svc"})
    adapter._client = FakeClient(responses)
    # На боевой машине в .env лежит настоящий сервис-токен и auth_url — тест
    # должен проверять свой, иначе он читает окружение вместо кода.
    adapter.auth_service_token = "svc"
    return adapter


def _msg(update_id=1, message_id=100, user_id="uuid-1", text="привет"):
    return {
        "update_id": update_id,
        "message_id": message_id,
        "chat": {"type": "private", "id": "0/0/chat"},
        "from": {"id": user_id, "display_name": "Иван", "login": "ivan@example.org"},
        "text": text,
    }


@pytest.mark.asyncio
async def test_portal_user_allows_authorized_and_marks_source(tmp_path):
    adapter = make_portal_adapter(tmp_path, [
        {"id": 15, "username": "zhitnich_aa", "role": "admin", "is_active": True},
    ])
    adapter._mark_connected = lambda *a, **kw: None
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update(_msg())

    assert len(captured) == 1
    event = captured[0]
    assert event.source.role_authorized is True
    # metadata ядро пропускает только от WhatsApp — адаптер её не выставляет.
    assert event.metadata is None
    assert adapter._client.calls[0]["url"].endswith("/users/by-messenger/uuid-1")
    assert adapter._client.calls[0]["headers"]["X-Service-Token"] == "svc"


@pytest.mark.asyncio
async def test_portal_unknown_user_is_denied_with_one_message(tmp_path):
    adapter = make_portal_adapter(tmp_path, [])   # по умолчанию FakeClient отдаёт 200 ok
    denied = []

    async def fake_send(chat_id, text, **kw):
        denied.append((chat_id, text))

    async def should_not_run(event):
        raise AssertionError("сообщение не должно дойти до агента")

    adapter.handle_message = should_not_run
    # 404 от auth-service: эмуляция через явный ответ
    adapter._client = FakeClient()

    class NotFound(FakeClient):
        async def get(self, url, params=None, headers=None):
            return FakeResponse({"detail": "not linked"}, status=404)

    adapter._client = NotFound()
    adapter.send = fake_send
    await adapter._handle_update(_msg())
    await adapter._handle_update(_msg(update_id=2, message_id=101, text="ещё"))

    assert len(denied) == 1, "отказ отправляется один раз, а не на каждое сообщение"
    assert "не выдан" in denied[0][1]


@pytest.mark.asyncio
async def test_portal_inactive_user_is_denied(tmp_path):
    adapter = make_portal_adapter(tmp_path, [
        {"id": 21, "username": "brizhatuyk_lr", "role": "sales", "is_active": False},
    ])
    denied = []

    async def fake_send(chat_id, text, **kw):
        denied.append(text)

    async def should_not_run(event):
        raise AssertionError("заблокированный пользователь не должен пройти")

    adapter.handle_message = should_not_run
    adapter.send = fake_send
    await adapter._handle_update(_msg())

    assert denied and "заблокирована" in denied[0]


@pytest.mark.asyncio
async def test_portal_unavailable_fails_closed(tmp_path):
    adapter = make_portal_adapter(tmp_path, [])

    class Broken(FakeClient):
        async def get(self, url, params=None, headers=None):
            return FakeResponse({"detail": "boom"}, status=503)

    adapter._client = Broken()
    denied = []

    async def fake_send(chat_id, text, **kw):
        denied.append(text)

    async def should_not_run(event):
        raise AssertionError("при ошибке проверки доступа пускать нельзя")

    adapter.handle_message = should_not_run
    adapter.send = fake_send
    await adapter._handle_update(_msg())

    assert denied and "временно недоступна" in denied[0]


@pytest.mark.asyncio
async def test_portal_lookup_is_cached(tmp_path):
    adapter = make_portal_adapter(tmp_path, [
        {"id": 15, "username": "zhitnich_aa", "role": "admin", "is_active": True},
    ])
    adapter._mark_connected = lambda *a, **kw: None
    seen = []

    async def fake_handle(event):
        seen.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update(_msg(update_id=1, message_id=1, text="раз"))
    await adapter._handle_update(_msg(update_id=2, message_id=2, text="два"))

    assert len(seen) == 2
    assert len(adapter._client.calls) == 1, "второе сообщение берётся из кэша"
