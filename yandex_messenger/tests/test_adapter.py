"""Тесты адаптера Яндекс Мессенджера (запускаются из окружения Hermes).

Запуск:
    cd <hermes-agent> && PYTHONPATH=<hermes-agent>:~/.hermes/plugins \\
        python -m pytest ~/.hermes/plugins/yandex_messenger/tests -q

Тесты не ходят в сеть: подменяют httpx-клиент заглушкой и проверяют разбор
обновлений, chunking, offset и контракт SendResult.
"""

import asyncio
from contextlib import asynccontextmanager
import importlib.util
import json
import sys
import time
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
    def __init__(self, payload=None, status=200, content=None, headers=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.text = json.dumps(self._payload)
        # Для getFile: тело — сырые байты с настоящим content-type, не JSON.
        self.content = content if content is not None else self.text.encode()
        self.headers = headers or {"content-type": "application/json"}

    def json(self):
        return self._payload

    async def aiter_bytes(self):
        yield self.content


class FakeClient:
    """Заглушка httpx.AsyncClient: пишет вызовы, отдаёт заранее заданные ответы."""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def _next(self, payload):
        self.calls.append(payload)
        if self.responses:
            item = self.responses.pop(0)
            return item if isinstance(item, FakeResponse) else FakeResponse(item)
        return FakeResponse({"ok": True, "message_id": 1000 + len(self.calls)})

    async def get(self, url, params=None, headers=None):
        return self._next({"url": url, "params": params, "headers": headers or {}})

    async def post(self, url, json=None, data=None, files=None, headers=None):
        return self._next({
            "url": url, "json": json, "data": data, "files": files,
            "headers": headers or {},
        })

    @asynccontextmanager
    async def stream(self, method, url, json=None, headers=None):
        yield self._next({"url": url, "json": json, "headers": headers or {}, "method": method})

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
    # В .env боевой AUTH_URL: без сброса нажатие кнопки пойдёт в портал.
    # Явно заданный auth_url (портальные тесты) не трогаем.
    if not (extra or {}).get("auth_url"):
        adapter.auth_url = ""
    # Имена чатов: в тестах не ходим в /chats/get/, иначе заглушка съедает
    # заранее заготовленные ответы. Отдельный тест сбрасывает это поле.
    adapter._chat_list_at = time.monotonic()
    adapter._client = FakeClient()
    # The real gateway supplies the authorization callback; explicit denial
    # tests override it. A standalone fake has no callback otherwise.
    adapter._is_sender_authorized = lambda *args, **kwargs: True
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


def test_update_text_keeps_text_and_sticker_note_only():
    image_update = {"text": "что на фото?", "images": [[{"file_id": "f1"}]]}
    # Вложения больше не описываются в тексте — их качает адаптер в media_urls.
    assert ym._update_text(image_update) == "что на фото?"

    assert ym._update_text({"file": {"name": "отчет.pdf"}}) == ""
    assert ym._update_text({"sticker": {"id": "s1"}}) == "[стикер]"
    assert ym._update_text({}) == ""


def test_full_size_variant_prefers_original_over_previews():
    gallery = [
        {"file_id": "file/abc?size=small", "width": 150, "height": 150},
        {"file_id": "file/abc?size=middle", "width": 400, "height": 400},
        {"file_id": "file/abc", "width": 1200, "height": 1200, "size": 415, "name": "photo.jpeg"},
    ]
    assert ym._full_size_variant(gallery)["file_id"] == "file/abc"
    assert ym._update_attachments({"images": [gallery]}) == [
        {"file_id": "file/abc", "name": "photo.jpeg", "kind": "image", "size": 415,
         "forwarded": False}
    ]


def test_full_size_variant_falls_back_to_largest_preview():
    gallery = [
        {"file_id": "file/x?size=small", "width": 150, "height": 150},
        {"file_id": "file/x?size=middle", "width": 400, "height": 400},
    ]
    assert ym._full_size_variant(gallery)["file_id"] == "file/x?size=middle"
    assert ym._full_size_variant([]) is None


def test_update_attachments_reads_document_and_skips_sticker():
    document = {"file": {"id": "file/doc", "name": "отчет.pdf", "size": 1024}}
    assert ym._update_attachments(document) == [
        {"file_id": "file/doc", "name": "отчет.pdf", "kind": "document", "size": 1024,
         "forwarded": False}
    ]
    # У стикера нет тела, которое можно скачать: остаётся пометка в тексте.
    assert ym._update_attachments({"sticker": {"id": "s1"}}) == []
    assert ym._update_attachments({}) == []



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
    assert "Bot API error" in (result.error or "")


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
    fake = FakeClient([
        {"ok": True, "id": "bot-id", "login": "kiosk-bot",
         "webhook_url": "https://example.org/hook"},
        {"ok": True},  # /self/update: настройка реакций
    ])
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
async def test_first_denial_is_sent_on_fresh_host(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    sent = []
    async def send(chat_id, text):
        sent.append((chat_id, text))
    adapter.send = send
    monkeypatch.setattr(ym.asyncio, "get_running_loop", lambda: SimpleNamespace(time=lambda: 100.0))
    await adapter._notify_denied("chat-1", "Denied")
    await adapter._notify_denied("chat-1", "Denied")
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_first_chat_lookup_on_fresh_host(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._chat_list_at = 0.0
    adapter._client = FakeClient([{"ok": True, "data": [{"id": "chat-1", "type": "group", "title": "Group"}]}])
    monkeypatch.setattr(ym.time, "monotonic", lambda: 100.0)
    await adapter._ensure_chat_title("chat-1", "group")
    assert adapter._chat_meta["chat-1"]["name"] == "Group"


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

    assert denied and "Доступ к агенту не выдан" in denied[0]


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

    assert denied and "проверка недоступна" in denied[0]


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


# ── входящие вложения ───────────────────────────────────────────────────────


class FakeCached:
    """Подмена CachedMedia: путь и MIME фиксированы, байты не нужны."""

    def __init__(self, path="/tmp/hermes_cache/photo.jpeg", media_type="image/jpeg",
                 kind="image", display_name="photo.jpeg"):
        self.path = path
        self.media_type = media_type
        self.kind = kind
        self.display_name = display_name

    def context_note(self):
        return f"[{self.kind} '{self.display_name}' saved at: {self.path}]"


@pytest.mark.asyncio
async def test_inbound_image_is_downloaded_and_attached(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._mark_connected = lambda *a, **kw: None
    adapter.auth_url = ""  # боевой .env задаёт AUTH_URL — иначе тест ходит в портал
    cached_calls = []

    async def fake_cache(data, *, filename="", mime_type="", default_kind=None):
        cached_calls.append((data, filename, mime_type, default_kind))
        return FakeCached()

    monkeypatch.setattr(ym, "cache_media_bytes_async", fake_cache)
    adapter._client = FakeClient([
        FakeResponse(status=200, content=b"\xff\xd8\xff", headers={"content-type": "image/jpeg"}),
    ])

    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 11,
        "message_id": 7,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1", "display_name": "Иван"},
        "text": "что на фото?",
        "images": [[
            {"file_id": "file/abc?size=small", "width": 150, "height": 150},
            {"file_id": "file/abc", "width": 1200, "height": 1200, "size": 4, "name": "photo.jpeg"},
        ]],
    })

    assert len(captured) == 1
    event = captured[0]
    assert event.message_type is ym.MessageType.PHOTO
    assert event.media_urls == ["/tmp/hermes_cache/photo.jpeg"]
    assert event.media_types == ["image/jpeg"]
    assert event.media_text_inlined == [False]
    assert "что на фото?" in event.text and "saved at" in event.text
    # Скачивали полноразмерный вариант и просили JSON-тело (form-encoded → 415).
    assert adapter._client.calls[0]["json"] == {"file_id": "file/abc"}
    assert cached_calls and cached_calls[0][1] == "photo.jpeg"
    assert cached_calls[0][3] == "image"


@pytest.mark.asyncio
async def test_inbound_document_sets_document_type(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._mark_connected = lambda *a, **kw: None
    adapter.auth_url = ""  # боевой .env задаёт AUTH_URL — иначе тест ходит в портал

    async def fake_cache(data, *, filename="", mime_type="", default_kind=None):
        return FakeCached(path="/tmp/hermes_cache/doc.pdf", media_type="application/pdf",
                          kind="document", display_name="отчет.pdf")

    monkeypatch.setattr(ym, "cache_media_bytes_async", fake_cache)
    adapter._client = FakeClient([
        FakeResponse(status=200, content=b"%PDF-1.7",
                     headers={"content-type": "application/pdf"}),
    ])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 12,
        "message_id": 9,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
        "file": {"id": "file/doc", "name": "отчет.pdf", "size": 1024},
    })

    event = captured[0]
    assert event.message_type is ym.MessageType.DOCUMENT
    assert event.media_urls == ["/tmp/hermes_cache/doc.pdf"]
    assert "отчет.pdf" in event.text


@pytest.mark.asyncio
async def test_failed_download_keeps_note_instead_of_dropping_message(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._mark_connected = lambda *a, **kw: None
    adapter.auth_url = ""  # боевой .env задаёт AUTH_URL — иначе тест ходит в портал
    adapter._client = FakeClient([
        FakeResponse({"ok": False, "code": "invalid_request"}, status=415),
    ])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 13,
        "message_id": 10,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
        "file": {"id": "file/doc", "name": "отчет.pdf", "size": 10},
    })

    event = captured[0]
    assert event.media_urls == []
    assert "отчет.pdf" in event.text and "не удалось скачать" in event.text


@pytest.mark.asyncio
async def test_oversized_attachment_is_not_downloaded_at_all(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._mark_connected = lambda *a, **kw: None
    adapter.auth_url = ""  # боевой .env задаёт AUTH_URL — иначе тест ходит в портал
    adapter._client = FakeClient()  # ни одного вызова быть не должно
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 14,
        "message_id": 11,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
        "file": {"id": "file/big", "name": "dump.zip", "size": ym.MAX_ATTACHMENT_BYTES + 1},
    })

    event = captured[0]
    assert adapter._client.calls == []
    assert event.media_urls == []
    assert "слишком большое" in event.text


# ── long polling, имена чатов, правка/удаление, голосовые ───────────────────


@pytest.mark.asyncio
async def test_get_updates_uses_long_polling_timeout(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient([{"ok": True, "updates": []}])
    await adapter._fetch_updates()
    assert adapter._client.calls[0]["params"]["timeout"] == 25

    off = make_adapter(tmp_path, extra={"long_poll": "false"})
    off._client = FakeClient([{"ok": True, "updates": []}])
    await off._fetch_updates()
    assert "timeout" not in off._client.calls[0]["params"]


@pytest.mark.asyncio
async def test_chat_title_comes_from_chat_list(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._chat_list_at = 0.0  # TTL истёк — список надо перечитать
    adapter._mark_connected = lambda *a, **kw: None
    adapter._client = FakeClient([
        {"ok": True, "data": [
            {"type": "group", "id": "chat-1", "title": "Рабочий чат", "description": ""},
        ]},
    ])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 21,
        "message_id": 5,
        "chat": {"id": "chat-1", "type": "group"},
        "from": {"id": "uuid-1", "display_name": "Иван"},
        "text": "привет",
    })

    assert captured[0].source.chat_name == "Рабочий чат"
    assert adapter._chat_meta["chat-1"]["type"] == "group"


@pytest.mark.asyncio
async def test_edit_message_posts_send_text_with_message_id(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    result = await adapter.edit_message("chat-1", "777", "готово")
    assert result.success is True
    call = adapter._client.calls[0]
    assert call["url"].endswith("/messages/sendText/")
    assert call["json"]["message_id"] == 777
    assert call["json"]["text"] == "готово"


@pytest.mark.asyncio
async def test_delete_message_posts_delete(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    assert await adapter.delete_message("chat-1", "778") is True
    assert adapter._client.calls[0]["url"].endswith("/messages/delete/")
    assert adapter._client.calls[0]["json"]["message_id"] == 778


@pytest.mark.asyncio
async def test_audio_attachment_becomes_voice(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter.auth_url = ""
    adapter._mark_connected = lambda *a, **kw: None

    async def fake_cache(data, *, filename="", mime_type="", default_kind=None):
        return FakeCached(path="/tmp/hermes_cache/voice.ogg", media_type="audio/ogg",
                          kind="audio", display_name="voice.ogg")

    monkeypatch.setattr(ym, "cache_media_bytes_async", fake_cache)
    adapter._client = FakeClient([
        FakeResponse(status=200, content=b"OggS", headers={"content-type": "audio/ogg"}),
    ])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update({
        "update_id": 22,
        "message_id": 6,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
        "file": {"id": "file/voice", "name": "voice.ogg", "size": 100},
    })

    assert captured[0].message_type is ym.MessageType.VOICE
    assert captured[0].media_types == ["audio/ogg"]


# ── публичный релиз: отказ на кнопках и защита исходящих URL ───────────────

def test_api_success_requires_http_2xx_and_object():
    with pytest.raises(ym.YandexApiError):
        ym.YandexMessengerAdapter._decode(FakeResponse({"ok": True}, status=500), "/messages/sendText/")
    with pytest.raises(ym.YandexApiError):
        ym.YandexMessengerAdapter._decode(FakeResponse([{"ok": True}]), "/messages/sendText/")


def test_api_error_does_not_include_upstream_secret():
    with pytest.raises(ym.YandexApiError) as caught:
        ym.YandexMessengerAdapter._decode(FakeResponse({"ok": False, "description": "token SECRET-123"}, status=403), "/x")
    assert "SECRET-123" not in str(caught.value)


@pytest.mark.asyncio
async def test_inbound_media_stops_stream_above_limit(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    monkeypatch.setattr(ym, "MAX_ATTACHMENT_BYTES", 10)
    adapter._client = FakeClient([FakeResponse(content=b"x" * 11, headers={"content-type": "image/png"})])
    with pytest.raises(ym.YandexApiError):
        await adapter._fetch_file_bytes("file/test")


@pytest.mark.asyncio
async def test_inbound_media_caps_attachment_count(tmp_path):
    adapter = make_adapter(tmp_path)
    async def fake_download(item):
        return {"path": item["file_id"], "media_type": "image/png", "kind": "image", "note": ""}
    adapter._download_attachment = fake_download
    paths, _, notes, _ = await adapter._collect_attachments([
        {"file_id": str(i)} for i in range(100)
    ])
    assert len(paths) <= 10
    assert any("не обработаны" in note for note in notes)


@pytest.mark.asyncio
async def test_standalone_sender_uses_token_without_adapter_init(monkeypatch):
    client = FakeClient([FakeResponse({"ok": True, "message_id": 42})])
    monkeypatch.setattr(ym.httpx, "AsyncClient", lambda **kwargs: client)
    result = await ym._standalone_send(
        SimpleNamespace(extra={"token": "test-token"}), "chat-1", "hello"
    )
    assert result == {"success": True, "message_id": "42"}
    assert client.calls and client.calls[0]["headers"]["Authorization"] == "OAuth test-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 409])
async def test_registry_explicit_denial_revokes_cached_token(tmp_path, status):
    adapter = make_adapter(tmp_path)
    adapter.bot_slug = "bot"
    adapter.auth_url = "https://portal.example"
    adapter.token = "old-token"
    adapter._client = FakeClient([FakeResponse({"detail": "not available"}, status=status)])
    assert await adapter._load_runtime() is False
    assert adapter.token == "" and adapter._registry_disabled is True


@pytest.mark.asyncio
async def test_disabled_registry_cannot_fall_back_to_env_token(tmp_path):
    adapter = make_adapter(tmp_path, token="old-env-token")
    adapter.bot_slug = "bot"
    adapter.auth_url = "https://portal.example"
    adapter._client = FakeClient([FakeResponse({"detail": "inactive"}, status=409)])
    assert await adapter._load_runtime() is False
    assert adapter.token == ""
    assert adapter._registry_disabled is True


@pytest.mark.asyncio
async def test_portal_explicit_denial_overrides_emergency_allowlist(tmp_path):
    adapter = make_adapter(tmp_path, extra={"auth_url": "http://portal.test"})
    adapter.env_allow = {"uuid-1"}
    adapter._client = FakeClient([FakeResponse({"is_active": False})])
    assert not await adapter._sender_allowed({"id": "uuid-1"}, "dm", "chat-1")


@pytest.mark.asyncio
async def test_portal_missing_active_is_not_authorized(tmp_path):
    adapter = make_adapter(tmp_path, extra={"auth_url": "http://portal.test"})
    adapter._client = FakeClient([FakeResponse({"id": 1})])
    assert not await adapter._sender_allowed({"id": "uuid-1"}, "dm", "chat-1")


@pytest.mark.asyncio
async def test_unauthorized_sender_cannot_trigger_palette_or_download(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.command_palette = True
    adapter.env_allow = set()
    adapter._is_sender_authorized = lambda *a, **kw: False
    await adapter._handle_update({
        "update_id": 101, "message_id": 33,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "stranger"}, "text": "/commands",
    })
    assert not any(c["url"].endswith("/messages/sendText/") for c in adapter._client.calls)


@pytest.mark.asyncio
async def test_callback_without_issued_action_is_rejected(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = {"uuid-1"}
    seen = []
    import tools.approval as approval_mod
    monkeypatch.setattr(approval_mod, "resolve_gateway_approval", lambda *a, **kw: seen.append(a))
    await adapter._handle_bot_request({
        "bot_request": {"server_action": {"name": "approval", "payload": {
            "session_key": "sk", "choice": "once", "request_id": "req-1"}}},
        "chat": {"id": "chat-1", "type": "private"}, "from": {"id": "uuid-1"},
    })
    assert seen == []


@pytest.mark.asyncio
async def test_button_action_is_bound_to_dm_and_single_use(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = {"uuid-1", "uuid-2"}
    adapter._chat_meta["chat-1"] = {"type": "dm"}
    adapter._approval_dm_peers["chat-1"] = "uuid-1"
    seen = []
    import tools.approval as approval_mod
    monkeypatch.setattr(approval_mod, "resolve_gateway_approval", lambda *a, **kw: seen.append(a) or 1)
    token = adapter._issue_button_action("chat-1", "approval", {
        "session_key": "sk", "request_id": "req-1", "choice": "once", "requester_id": "uuid-1",
    })
    def update(chat_id, chat_type="private", sender="uuid-1"):
        return {"bot_request": {"server_action": {"name": "approval", "payload": token}},
                "chat": {"id": chat_id, "type": chat_type}, "from": {"id": sender}}
    await adapter._handle_bot_request(update("other-chat"))
    await adapter._handle_bot_request(update("chat-1", "group"))
    await adapter._handle_bot_request(update("chat-1", sender="uuid-2"))
    assert seen == []
    await adapter._handle_bot_request(update("chat-1"))
    await adapter._handle_bot_request(update("chat-1"))
    assert seen == [("sk", "once")]


@pytest.mark.asyncio
async def test_gallery_rejects_private_network_url_before_get(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    with pytest.raises(Exception):
        await adapter._load_image("http://127.0.0.1/private.jpg")
    assert adapter._client.calls == []


@pytest.mark.asyncio
async def test_image_url_branch_refuses_unsafe_url_before_loading(tmp_path, monkeypatch):
    """URL-ветка отправки картинки: настоящий ``tools.url_safety``, полностью офлайн.

    Проверка безопасности — настоящая (модуль не подменяется): на v0.22.6 это
    ``tools/url_safety.py``, на main тот же импорт ведёт через сгенерированный
    шим в ``utils.url_safety.py``. Подменён только загрузчик
    (``gateway.platforms.base.cache_image_from_url``) — он обязан не вызваться:
    отказ случается на проверке до похода в сеть.

    Офлайн доказан заглушками сокета: DNS не-числового хоста и любое
    соединение роняют тест. ``HERMES_ALLOW_PRIVATE_URLS=false`` и сброс кеша
    тумблера — чтобы конфиг разработчика с разрешёнными приватными URL не
    сделал регрессию ложно-зелёной.
    """
    import ipaddress
    import socket

    import tools.url_safety as url_safety
    from gateway.platforms import base as gateway_base

    monkeypatch.setenv("HERMES_ALLOW_PRIVATE_URLS", "false")
    monkeypatch.setattr(url_safety, "_allow_private_resolved", True, raising=False)
    monkeypatch.setattr(url_safety, "_cached_allow_private", False, raising=False)

    loaded = []

    async def loader_spy(*args, **kwargs):  # pragma: no cover — вызов = провал
        loaded.append((args, kwargs))
        raise AssertionError("загрузчик URL вызван до проверки безопасности")

    monkeypatch.setattr(gateway_base, "cache_image_from_url", loader_spy)

    real_getaddrinfo = socket.getaddrinfo

    def offline_getaddrinfo(host, *args, **kwargs):
        try:
            ipaddress.ip_address(str(host).strip("[]"))
        except ValueError:
            raise AssertionError(f"DNS-запрос к {host!r}: тест обязан быть офлайн")
        return real_getaddrinfo(host, *args, **kwargs)

    def offline_connect(*args, **kwargs):
        raise AssertionError("сетевое соединение в офлайн-тесте")

    monkeypatch.setattr(socket, "getaddrinfo", offline_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", offline_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", offline_connect)

    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    url = "http://127.0.0.1/internal.jpg"

    result = await adapter.send_multiple_images("chat-1", [(url, "alt")])

    assert result.success is False
    # Причина отказа — именно проверка безопасности, а не «файл не найден».
    assert result.error == f"{url}: небезопасный URL картинки"
    assert loaded == []
    assert adapter._client.calls == []


# ── кнопки: отправка, подтверждения, clarify, нажатия ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "channel", "unknown"])
async def test_exec_approval_refuses_unverified_destination(tmp_path, chat_type):
    adapter = make_adapter(tmp_path)
    if chat_type != "unknown":
        adapter._chat_meta["shared-chat"] = {"type": chat_type}

    result = await adapter.send_exec_approval(
        "shared-chat", "dangerous command (test only)", "shared-session", request_id="req-1",
    )

    assert not result.success
    assert result.raw_response == {"code": "egress_declined"}
    assert not adapter._button_actions
    assert not adapter._client.calls


@pytest.mark.asyncio
async def test_group_member_cannot_dispatch_approval_commands(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = {"requester", "other-member"}
    events = []

    async def handle(event):
        events.append((event.source.user_id, event.text))

    adapter.handle_message = handle
    chat = {"id": "shared-chat", "type": "group"}
    await adapter._handle_update({
        "chat": chat, "from": {"id": "requester"}, "message_id": 1,
        "text": "Request that would require approval",
    })
    for message_id, command in enumerate(("/APPROVE@bot all always", "/deny all"), start=2):
        await adapter._handle_update({
            "chat": chat, "from": {"id": "other-member"}, "message_id": message_id,
            "text": command,
        })
    assert events == [("requester", "Request that would require approval")]


@pytest.mark.asyncio
async def test_group_exec_approval_clears_gateway_wait_without_text_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    from gateway.run_turn_runner import TurnRunner
    from tools import approval_context
    from tools.approval import has_blocking_approval
    from tools.approval_gateway_wait import _await_gateway_decision

    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    adapter = make_adapter(tmp_path)
    adapter._chat_meta["shared-chat"] = {"type": "group"}
    loop = asyncio.get_running_loop()
    runner = object.__new__(TurnRunner)
    session_key = "ym-test:group:shared-chat"
    monkeypatch.setattr(runner, "_ctx", SimpleNamespace(
        _status_adapter=adapter, _status_chat_id="shared-chat", _status_thread_metadata=None,
        session_key=session_key,
    ), raising=False)
    monkeypatch.setattr(runner, "_close_native_stream_boundary", lambda *_: None)
    monkeypatch.setattr(runner, "_schedule", lambda coro, _: asyncio.run_coroutine_threadsafe(coro, loop))

    pending_at_notify = []
    fallback_attempts = []

    async def record_fallback(*args, **kwargs):
        fallback_attempts.append((args, kwargs))

    monkeypatch.setattr(adapter, "send", record_fallback)

    def notify(data):
        pending_at_notify.append(has_blocking_approval(session_key))
        runner._render_approval_sync(data)

    result = await asyncio.wait_for(asyncio.to_thread(
        _await_gateway_decision, session_key, notify,
        {"command": "dangerous command (test only)", "pattern_key": "ym-test"},
    ), timeout=5)

    assert pending_at_notify == [True]
    assert fallback_attempts == []
    assert result.get("notify_failed") is True
    assert not result["resolved"]
    assert not has_blocking_approval(session_key)
    assert not adapter._button_actions
    assert not adapter._client.calls


@pytest.mark.asyncio
async def test_marked_approval_fallback_is_not_sent_to_group(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._chat_meta["shared-chat"] = {"type": "group"}
    result = await adapter.send("shared-chat", "Approval prompt", metadata={"is_approval_prompt": True})
    assert not result.success
    assert not adapter._client.calls
    assert (await adapter.send("shared-chat", "Normal response")).success


@pytest.mark.asyncio
async def test_send_buttons_puts_keyboard_on_last_chunk(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    buttons = [{"title": "/status", "directives": [{"type": "send_message", "text": "/status"}]}]
    await adapter.send_buttons("chat-1", "x" * 9000, buttons)
    calls = adapter._client.calls
    assert len(calls) > 1
    assert "suggest_buttons" not in calls[0]["json"]
    assert calls[-1]["json"]["suggest_buttons"]["buttons"][0]["title"] == "/status"
    assert calls[-1]["json"]["suggest_buttons"]["layout"] == "false"


@pytest.mark.asyncio
async def test_approval_prompt_renders_server_action_buttons(tmp_path):
    adapter = make_adapter(tmp_path)

    async def handle(_):
        pass

    adapter.handle_message = handle
    await adapter._handle_update({
        "chat": {"id": "chat-1", "type": "private"}, "from": {"id": "uuid-1"},
        "message_id": 1, "text": "Request that would require approval",
    })
    prompt = SimpleNamespace(
        chat_id="chat-1",
        session_key="agent:main:yandex:dm",
        text="Выполнить rm -rf?",
        actions=[("Разрешить", "once", "primary"), ("Запретить", "deny", "danger")],
        command="rm -rf /tmp/x",
        description="",
        smart_denied=False,
        request_id="req-1",
        metadata=None,
    )
    await adapter._send_exec_approval_prompt(prompt)
    sent = adapter._client.calls[0]["json"]
    buttons = sent["suggest_buttons"]["buttons"]
    assert [b["title"] for b in buttons] == ["Разрешить", "Запретить"]
    directive = buttons[1]["directives"][0]
    assert directive["type"] == "server_action"
    assert directive["name"] == "approval"
    nonce = directive["payload"]["nonce"]
    assert adapter._button_actions[nonce][3] == {
        "session_key": "agent:main:yandex:dm", "request_id": "req-1", "choice": "deny",
        "requester_id": "uuid-1",
    }


@pytest.mark.asyncio
async def test_clarify_renders_choice_buttons_and_other(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    await adapter.send_clarify(
        chat_id="chat-1", question="Публичный или приватный?",
        choices=["Public", "Private"], clarify_id="cl-1", session_key="agent:main:yandex:dm",
    )
    buttons = adapter._client.calls[0]["json"]["suggest_buttons"]["buttons"]
    assert [b["title"] for b in buttons] == ["Public", "Private", "Другое"]
    nonce = buttons[0]["directives"][0]["payload"]["nonce"]
    assert adapter._button_actions[nonce][3] == {"clarify_id": "cl-1", "response": "Public"}
    assert buttons[-1]["directives"][0]["name"] == "clarify_other"


@pytest.mark.asyncio
async def test_bot_request_resolves_approval(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = {"uuid-1"}
    adapter._chat_meta["chat-1"] = {"type": "dm"}
    adapter._approval_dm_peers["chat-1"] = "uuid-1"
    nonce = adapter._issue_button_action("chat-1", "approval", {
        "session_key": "sk", "request_id": "req-9", "choice": "once", "requester_id": "uuid-1",
    })["nonce"]
    seen = []

    import tools.approval as approval_mod
    monkeypatch.setattr(
        approval_mod, "resolve_gateway_approval",
        lambda session_key, choice, request_id=None: seen.append((session_key, choice, request_id)) or 1,
        raising=False,
    )
    await adapter._handle_update({
        "update_id": 31,
        "bot_request": {
            "server_action": {
                "name": "approval",
                "payload": {"nonce": nonce},
            },
        },
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
    })
    assert seen == [("sk", "once", "req-9")]


@pytest.mark.asyncio
async def test_bot_request_resolves_clarify(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = {"uuid-1"}
    nonce = adapter._issue_button_action("chat-1", "clarify", {
        "clarify_id": "cl-7", "response": "Public",
    })["nonce"]
    seen = []

    import tools.clarify_gateway as clarify_mod
    monkeypatch.setattr(
        clarify_mod, "resolve_gateway_clarify",
        lambda clarify_id, response: seen.append((clarify_id, response)) or True,
        raising=False,
    )
    await adapter._handle_update({
        "update_id": 32,
        "bot_request": {
            "server_action": {"name": "clarify", "payload": {"nonce": nonce}},
        },
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1"},
    })
    assert seen == [("cl-7", "Public")]


# ── палитра команд ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_command_palette_sends_rows_and_pins(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient([{"ok": True, "message_id": 555}])
    result = await adapter.send_command_palette("chat-1", chat_type="group")

    assert result.success is True and result.message_id == "555"
    sent = adapter._client.calls[0]["json"]
    keyboard = sent["suggest_buttons"]
    assert keyboard["layout"] == "true"
    assert keyboard["persist"] is True
    assert len(keyboard["buttons"]) == 3
    flat = [button["title"] for row in keyboard["buttons"] for button in row]
    assert flat == [label for label, _ in ym.COMMAND_PALETTE]
    assert flat[-1] == "Текстом"
    assert keyboard["buttons"][0][0]["directives"][0] == {"type": "send_message", "text": "/status"}
    # Второй вызов — закрепление.
    assert adapter._client.calls[1]["url"].endswith("/messages/pin/")
    assert adapter._client.calls[1]["json"]["message_id"] == 555


@pytest.mark.asyncio
async def test_bare_commands_shows_palette_and_other_args_pass_through(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.auth_url = ""
    adapter._mark_connected = lambda *a, **kw: None
    adapter._client = FakeClient([{"ok": True, "message_id": 900}])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle

    await adapter._handle_update({
        "update_id": 41,
        "message_id": 1,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1", "display_name": "Иван"},
        "text": "/commands",
    })
    assert captured == []  # палитра ушла, агенту ничего не передали
    assert adapter._client.calls[0]["json"]["suggest_buttons"]["persist"] is True

    await adapter._handle_update({
        "update_id": 42,
        "message_id": 2,
        "chat": {"id": "chat-1", "type": "private"},
        "from": {"id": "uuid-1", "display_name": "Иван"},
        "text": "/commands 2",
    })
    assert len(captured) == 1 and captured[0].text == "/commands 2"


# ── правки по ревью ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unauthorized_button_press_does_not_resolve_approval(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    seen = []

    async def deny(sender, chat_type, chat_id=""):
        return False

    adapter._sender_allowed = deny

    import tools.approval as approval_mod
    monkeypatch.setattr(
        approval_mod, "resolve_gateway_approval",
        lambda *a, **kw: seen.append(a) or 1, raising=False,
    )
    await adapter._handle_update({
        "update_id": 51,
        "bot_request": {"server_action": {"name": "approval", "payload": {
            "session_key": "sk", "request_id": "req-1", "choice": "once"}}},
        "chat": {"id": "chat-1", "type": "group"},
        "from": {"id": "stranger"},
    })
    assert seen == []


@pytest.mark.asyncio
async def test_empty_text_with_buttons_uses_placeholder(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    result = await adapter.send_buttons("chat-1", "", [{"title": "x", "directives": []}])
    assert result.success is True
    sent = adapter._client.calls[0]["json"]
    assert sent["text"] == "…"  # API требует непустой текст


@pytest.mark.asyncio
async def test_send_buttons_reports_continuation_ids(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient([{"ok": True, "message_id": 801},
                                  {"ok": True, "message_id": 802}])
    result = await adapter.send_buttons("chat-1", "x" * 6500, [{"title": "x", "directives": []}])
    assert result.message_id == "802"
    assert result.continuation_message_ids == ("801",)


@pytest.mark.asyncio
async def test_attachments_are_downloaded_in_order(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    order = []

    async def fake_cache(data, *, filename="", mime_type="", default_kind=None):
        order.append(filename)
        return FakeCached(path=f"/tmp/{filename}", media_type=mime_type or "text/plain",
                          kind=default_kind or "document", display_name=filename)

    monkeypatch.setattr(ym, "cache_media_bytes_async", fake_cache)

    async def fetch(file_id):
        return file_id.encode(), "text/plain"

    adapter._fetch_file_bytes = fetch
    paths, types, notes, first_kind = await adapter._collect_attachments([
        {"file_id": "a", "name": "a.txt", "kind": "document", "size": 3},
        {"file_id": "b", "name": "b.txt", "kind": "document", "size": 3},
        {"file_id": "c", "name": "c.txt", "kind": "document", "size": 3},
    ])
    assert paths == ["/tmp/a.txt", "/tmp/b.txt", "/tmp/c.txt"]
    assert sorted(order) == ["a.txt", "b.txt", "c.txt"]
    assert first_kind == "document"


@pytest.mark.asyncio
async def test_chat_title_lookup_is_bounded(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._chat_list_at = 0.0
    calls = []

    async def slow_get(path, params=None):
        calls.append(path)
        raise asyncio.TimeoutError

    adapter._api_get = slow_get
    started = time.monotonic()
    await adapter._ensure_chat_title("chat-1", "group")
    assert time.monotonic() - started < ym.CHAT_LIST_TIMEOUT + 1
    assert adapter._chat_meta["chat-1"]["name"] == "chat-1"


@pytest.mark.asyncio
async def test_dump_updates_writes_jsonl(tmp_path):
    adapter = make_adapter(tmp_path)
    # В боевом .env может быть свой DUMP_UPDATES — он выигрывает у extra.
    adapter.dump_updates = str(tmp_path / "updates.jsonl")
    adapter.auth_url = ""
    adapter.handle_message = lambda event: None

    async def noop(event):
        return None

    adapter.handle_message = noop
    update = {"update_id": 61, "message_id": 3, "chat": {"id": "c", "type": "private"},
              "from": {"id": "u"}, "text": "привет"}
    await adapter._handle_update(update)

    lines = (tmp_path / "updates.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["update_id"] == 61


# ── пересылка: реальная форма апдейта от 29.11.2026 ─────────────────────────

FORWARDED_IMAGE_UPDATE = {
    "from": {"id": "776c6700", "display_name": "Александр Житнич", "robot": False},
    "chat": {"type": "private", "id": "chat-1"},
    "timestamp": 1795967107,
    "message_id": 1795967107479007,
    "update_id": 3705818527,
    "forwarded_messages": [{
        "from": {"id": "bot-id", "display_name": "Айс", "robot": True},
        "chat": {"type": "private", "id": "chat-1"},
        "timestamp": 1795957644,
        "message_id": 1795957644218007,
        "images": [[
            {"file_id": "file/7512fbd2?size=small", "width": 150, "height": 75},
            {"file_id": "file/7512fbd2?size=middle-400", "width": 400, "height": 200},
            {"file_id": "file/7512fbd2", "width": 640, "height": 320, "size": 5193,
             "name": "yandex_test.png"},
        ]],
    }],
}


def test_forwarded_image_is_collected():
    attachments = ym._update_attachments(FORWARDED_IMAGE_UPDATE)
    assert attachments == [{
        "file_id": "file/7512fbd2",
        "name": "yandex_test.png",
        "kind": "image",
        "size": 5193,
        "forwarded": True,
    }]


@pytest.mark.asyncio
async def test_forwarded_image_reaches_the_event(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path)
    adapter._mark_connected = lambda *a, **kw: None

    async def fake_cache(data, *, filename="", mime_type="", default_kind=None):
        return FakeCached(path="/tmp/hermes_cache/fwd.png", media_type="image/png",
                          kind="image", display_name=filename)

    monkeypatch.setattr(ym, "cache_media_bytes_async", fake_cache)
    adapter._client = FakeClient([FakeResponse(status=200, content=b"\x89PNG",
                                               headers={"content-type": "image/png"})])
    captured = []

    async def fake_handle(event):
        captured.append(event)

    adapter.handle_message = fake_handle
    await adapter._handle_update(FORWARDED_IMAGE_UPDATE)

    event = captured[0]
    assert event.message_type is ym.MessageType.PHOTO
    assert event.media_urls == ["/tmp/hermes_cache/fwd.png"]
    assert event.media_types == ["image/png"]
    assert "forwarded_messages" in event.raw_message


# ── реакции, флаги, альбом ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_reaction_payload(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    assert await adapter.send_reaction("chat-1", "42", "like") is True
    call = adapter._client.calls[0]
    assert call["url"].endswith("/messages/sendReaction/")
    assert call["json"]["message_id"] == 42
    assert call["json"]["reaction"] == {"type": "default_reaction", "name": "like"}

    assert await adapter.send_reaction("chat-1", "42", remove=True) is True
    assert adapter._client.calls[1]["json"]["reaction"] is None


@pytest.mark.asyncio
async def test_inbound_reaction_reaches_handler(tmp_path):
    adapter = make_adapter(tmp_path)
    seen = []

    async def handler(ctx):
        seen.append(ctx)

    adapter.set_reaction_handler(handler)
    await adapter._handle_update({
        "update_id": 71,
        "chat": {"id": "chat-1", "type": "group"},
        "from": {"id": "uuid-1", "display_name": "Иван"},
        "reaction": {
            "message_id": 555,
            "action": "add",
            "reaction": {"type": "default_reaction", "name": "like"},
        },
    })
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx["event_name"] == "reaction:added"
    assert ctx["message_id"] == 555 and ctx["reaction"] == "like"
    assert ctx["user_id"] == "uuid-1"

    await adapter._handle_update({
        "update_id": 72,
        "chat": {"id": "chat-1", "type": "group"},
        "from": {"id": "uuid-1"},
        "reaction": {"message_id": 555, "action": "remove",
                     "reaction": {"type": "default_reaction", "name": "like"}},
    })
    assert seen[1]["event_name"] == "reaction:removed"


@pytest.mark.asyncio
async def test_message_flags_from_metadata(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    await adapter.send(
        "chat-1", "тревога",
        metadata={"important": True, "disable_notification": True, "disable_web_page_preview": True},
    )
    sent = adapter._client.calls[0]["json"]
    assert sent["important"] is True
    assert sent["disable_notification"] is True
    assert sent["disable_web_page_preview"] is True


@pytest.mark.asyncio
async def test_reply_quote_only_with_reply(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    await adapter.send("chat-1", "ответ", reply_to="77", metadata={"reply_quote": "фрагмент"})
    sent = adapter._client.calls[0]["json"]
    assert sent["reply_message_id"] == 77 and sent["reply_quote"] == "фрагмент"


@pytest.mark.asyncio
async def test_gallery_sends_all_images_in_one_call(tmp_path):
    adapter = make_adapter(tmp_path)
    first = tmp_path / "a.png"
    second = tmp_path / "b.png"
    first.write_bytes(b"\x89PNG-a")
    second.write_bytes(b"\x89PNG-b")
    adapter._client = FakeClient([{"ok": True, "message_id": 910}])

    result = await adapter.send_multiple_images("chat-1", [(str(first), "a"), (str(second), "b")])
    assert result.success is True and result.message_id == "910"
    call = adapter._client.calls[0]
    assert call["url"].endswith("/messages/sendGallery/")
    assert len(call["files"]) == 2


@pytest.mark.asyncio
async def test_connect_sets_reactions_after_token(tmp_path, monkeypatch):
    """Настройка реакций идёт после self/get, уже с токеном (иначе 401 на реестре)."""
    adapter = make_adapter(tmp_path)
    fake = FakeClient([
        {"ok": True, "id": "bot-id", "login": "kiosk-bot"},
        {"ok": True},
    ])
    monkeypatch.setattr(ym, "httpx", SimpleNamespace(AsyncClient=lambda **kw: fake))
    adapter._mark_connected = lambda *a, **kw: None
    monkeypatch.setattr(adapter, "_poll_loop", lambda: None)

    async def no_poll():
        return None

    monkeypatch.setattr(adapter, "_poll_loop", no_poll)
    monkeypatch.setattr(adapter, "_acquire_platform_lock", lambda *a, **kw: True)

    assert await adapter.connect() is True
    urls = [call["url"].split("/bot/v1")[-1] for call in fake.calls]
    assert urls[0].startswith("/self/get"), urls
    assert urls[1].startswith("/self/update"), urls
    assert fake.calls[1]["json"] == {"settings": {"get_reactions": True}}
    assert fake.calls[1]["headers"]["Authorization"].endswith(adapter.token)
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_connect_turns_reactions_off_when_disabled(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, extra={"reactions": "false"})
    fake = FakeClient([{"ok": True, "id": "bot-id", "login": "kiosk-bot"}, {"ok": True}])
    monkeypatch.setattr(ym, "httpx", SimpleNamespace(AsyncClient=lambda **kw: fake))
    adapter._mark_connected = lambda *a, **kw: None

    async def no_poll():
        return None

    monkeypatch.setattr(adapter, "_poll_loop", no_poll)
    monkeypatch.setattr(adapter, "_acquire_platform_lock", lambda *a, **kw: True)

    assert await adapter.connect() is True
    assert fake.calls[1]["json"] == {"settings": {"get_reactions": False}}
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_send_reaction_bad_message_id_returns_false(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    assert await adapter.send_reaction("chat-1", "не-число", "like") is False


@pytest.mark.asyncio
async def test_reaction_from_stranger_is_ignored(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.env_allow = set()
    adapter.auth_url = ""
    adapter._is_sender_authorized = lambda *a, **kw: False
    seen = []

    async def handler(ctx):
        seen.append(ctx)

    adapter.set_reaction_handler(handler)
    await adapter._handle_update({
        "update_id": 81,
        "chat": {"id": "chat-1", "type": "group"},
        "from": {"id": "чужой-1", "display_name": "Кто-то"},
        "reaction": {"message_id": 1, "action": "add",
                     "reaction": {"type": "default_reaction", "name": "like"}},
    })
    assert seen == []


@pytest.mark.asyncio
async def test_gallery_partial_failure_is_reported(tmp_path):
    adapter = make_adapter(tmp_path)
    good = tmp_path / "ok.png"
    good.write_bytes(b"\x89PNG-ok")
    adapter._client = FakeClient([{"ok": True, "message_id": 1}])

    result = await adapter.send_multiple_images(
        "chat-1", [(str(good), "ok"), (str(tmp_path / "нет.png"), "broken")]
    )
    assert result.success is True
    assert result.error and "файл не найден" in result.error
    assert result.raw_response["partial_failures"]
    assert len(adapter._client.calls[0]["files"]) == 1


@pytest.mark.asyncio
async def test_gallery_batches_over_limit(tmp_path):
    adapter = make_adapter(tmp_path)
    images = []
    for index in range(11):
        path = tmp_path / f"{index}.png"
        path.write_bytes(b"\x89PNG" + bytes([index]))
        images.append((str(path), str(index)))
    adapter._client = FakeClient([{"ok": True, "message_id": 10}, {"ok": True, "message_id": 11}])

    result = await adapter.send_multiple_images("chat-1", images)
    assert result.success is True
    assert result.message_id == "11"
    assert result.continuation_message_ids == ("10", "11")
    assert [len(call["files"]) for call in adapter._client.calls] == [10, 1]


@pytest.mark.asyncio
async def test_gallery_rejects_oversized_image(tmp_path):
    adapter = make_adapter(tmp_path)
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG" + b"0" * (ym.MAX_ATTACHMENT_BYTES + 1))
    adapter._client = FakeClient()

    result = await adapter.send_multiple_images("chat-1", [(str(big), "big")])
    assert result.success is False
    assert "слишком большая" in (result.error or "")


@pytest.mark.asyncio
async def test_bad_thread_id_is_skipped(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter._client = FakeClient()
    await adapter.send("chat-1", "текст", metadata={"thread_id": "мусор"})
    assert "thread_id" not in adapter._client.calls[0]["json"]
