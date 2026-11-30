from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import socket
import time
import uuid
from pathlib import Path
from typing import Any, Optional

try:  # httpx is a hard Hermes dependency; the guard keeps plugin import cheap
    import httpx
except ImportError:  # pragma: no cover - only on a broken install
    httpx = None  # type: ignore[assignment]

from hermes_constants import get_hermes_home
from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import (
    extra_or_secret as _extra_or_secret,
    get_scoped_secret as _get_scoped_secret,
    seed_extra_from_env as _seed_extra_from_env,
)
from gateway.platforms.base import BasePlatformAdapter, SendResult, cache_media_bytes_async
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import MessageDeduplicator

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://botapi.messenger.yandex.net/bot/v1"
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_LIMIT = 100
#: API принимает до 6000 символов; 5900 оставляет запас на префиксы.
MAX_TEXT_LENGTH = 5900
#: Пауза перед повтором после ошибки сети/5xx (секунды, с удвоением).
RETRY_BACKOFF = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)
HTTP_TIMEOUT = 30.0
STATE_FILE = "yandex_messenger_offset.json"
#: Long polling: сервер держит ответ до 25 с, если новых обновлений нет.
DEFAULT_LONG_POLL_TIMEOUT = 25.0
#: Как часто перечитываем список чатов (имена/типы) — он меняется редко.
CHAT_LIST_TTL = 600.0
#: Сколько ждём `/chats/get/` в горячем пути входящего сообщения.
CHAT_LIST_TIMEOUT = 3.0

#: Палитра команд: (подпись на кнопке, что отправить в чат от имени пользователя).
#: Нажатие приходит обычным сообщением, поэтому командовать может штатный шлюз.
COMMAND_PALETTE: tuple[tuple[str, str], ...] = (
    ("Статус", "/status"),
    ("Новая сессия", "/new"),
    ("Модель", "/model"),
    ("Сессии", "/sessions"),
    ("Стоп", "/stop"),
    ("Все команды", "/help"),
    ("Текстом", "/commands 1"),
)
#: Крупнее этого вложение не качаем: сообщение всё равно доедет текстом с пометкой.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

#: Сколько картинок кладём в один sendGallery. Документация потолок не называет,
#: 10 — заведомо безопасно; остальное уходит следующими альбомами.
MAX_GALLERY_IMAGES = 10
#: Сколько вложений качаем одновременно (галереи, альбомы).
MAX_PARALLEL_DOWNLOADS = 3

#: Тип чата Yandex → тип чата Hermes.
_CHAT_TYPES = {"private": "dm", "group": "group", "channel": "channel"}


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _bool_option(value: Any, default: bool, *, name: str) -> bool:
    """Boolean из env/extra. Незнакомое значение — false с предупреждением:
    опечатка `LONG_POLL=nope` не должна молча выключать long polling."""
    if value in (None, ""):
        return default
    parsed = _truthy(value)
    if not parsed and str(value).strip().lower() not in {"0", "false", "no", "off"}:
        logger.warning("yandex_messenger: %s=%r не boolean, считаю false", name, value)
    return parsed


def _split_text(text: str, limit: int = MAX_TEXT_LENGTH) -> list[str]:
    """Режем длинный ответ по границам строк, не разрывая слово без нужды."""
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:  # нет удобной границы — режем по пробелу
            cut = rest.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def _send_reply_target(reply_to: Optional[str], index: int) -> bool:
    """Ответ возможен только на первом куске и при числовом ``reply_to``."""
    return bool(index == 0 and reply_to and str(reply_to).isdigit())


def _send_target(chat_id: str) -> dict[str, str]:
    """Ровно один адресат: ``user_id:<uuid>`` / ``login:<строка>`` / иначе chat_id."""
    value = (chat_id or "").strip()
    if value.lower().startswith("user_id:"):
        return {"user_id": value.split(":", 1)[1]}
    if value.lower().startswith("login:"):
        return {"login": value.split(":", 1)[1]}
    if "@" in value and "/" not in value:
        return {"login": value}
    return {"chat_id": value}


def _update_text(update: dict) -> str:
    """Текст сообщения и пересланные сообщения — без описания вложений.

    Вложения качает адаптер и кладёт в ``media_urls`` с пометкой
    ``CachedMedia.context_note()``: пометка «скачивание не поддерживается»
    осталась бы в тексте и агент читал бы её вместо самого файла. Исключение —
    стикер: у него нет тела, которое можно скачать, поэтому только пометка.
    """
    parts: list[str] = []
    text = (update.get("text") or "").strip()
    if text:
        parts.append(text)
    if update.get("sticker"):
        parts.append("[стикер]")
    if update.get("forwarded_messages"):
        quoted = []
        for item in update["forwarded_messages"][:3]:
            author = (item.get("from") or {}).get("display_name") or "?"
            quoted.append(f"{author}: {(item.get('text') or '').strip()}")
        if quoted:
            parts.append("[пересланные сообщения]\n" + "\n".join(quoted))
    return "\n".join(part for part in parts if part).strip()


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _full_size_variant(gallery: Any) -> Optional[dict]:
    """Полноразмерный вариант одного снимка из галереи.

    В ``images`` приходит массив галерей, внутри — варианты одного снимка:
    превью с ``?size=small|middle|middle-400`` в ``file_id`` и оригинал без
    параметра, у которого есть ``name`` и ``size``. Берём оригинал; если его
    нет — самый крупный по площади.
    """
    variants = [v for v in (gallery or []) if isinstance(v, dict) and v.get("file_id")]
    if not variants:
        return None
    originals = [v for v in variants if "?size=" not in str(v["file_id"])]
    pool = originals or variants
    return max(
        pool,
        key=lambda v: (
            _as_int(v.get("width")) * _as_int(v.get("height")),
            _as_int(v.get("size")),
        ),
    )


def _attachments_from(payload: dict, *, forwarded: bool = False) -> list[dict[str, Any]]:
    """Вложения одного сообщения: ``images`` (галереи) и ``file``.

    Форма одинаковая у обычного сообщения и у элемента ``forwarded_messages``
    (проверено живым апдейтом 29.11.2026: внутри пересланного те же ``images``
    с вариантами ``?size=``). ``forwarded`` помечает происхождение, чтобы
    пометка в тексте была честной.
    """
    attachments: list[dict[str, Any]] = []
    for index, gallery in enumerate(payload.get("images") or []):
        variant = _full_size_variant(gallery if isinstance(gallery, list) else [gallery])
        if not variant:
            continue
        attachments.append({
            "file_id": str(variant["file_id"]),
            "name": str(variant.get("name") or f"image-{index + 1}.jpg"),
            "kind": "image",
            "size": _as_int(variant.get("size")),
            "forwarded": forwarded,
        })
    file_info = payload.get("file") or {}
    if isinstance(file_info, dict) and file_info.get("id"):
        attachments.append({
            "file_id": str(file_info["id"]),
            "name": str(file_info.get("name") or "file"),
            "kind": "document",
            "size": _as_int(file_info.get("size")),
            "forwarded": forwarded,
        })
    return attachments


def _update_attachments(update: dict) -> list[dict[str, Any]]:
    """Вложения обновления, готовые к скачиванию: обычные и пересланные."""
    attachments = _attachments_from(update)
    for item in update.get("forwarded_messages") or []:
        if isinstance(item, dict):
            attachments.extend(_attachments_from(item, forwarded=True))
    return attachments


class YandexMessengerAdapter(BasePlatformAdapter):
    """Адаптер Яндекс Мессенджера: polling внутрь, REST наружу."""

    def __init__(self, config: PlatformConfig, **kwargs: Any) -> None:
        super().__init__(config=config, platform=Platform("yandex_messenger"))
        extra = getattr(config, "extra", None) or {}
        self.token = str(_extra_or_secret(extra, "token", "YANDEX_MESSENGER_TOKEN") or "").strip()
        self.api_url = str(
            _extra_or_secret(extra, "api_url", "YANDEX_MESSENGER_API_URL") or DEFAULT_API_URL
        ).rstrip("/")
        raw_interval = _extra_or_secret(
            extra, "poll_interval", "YANDEX_MESSENGER_POLL_INTERVAL"
        )
        try:
            self.poll_interval = max(0.5, float(raw_interval)) if raw_interval else DEFAULT_POLL_INTERVAL
        except (TypeError, ValueError):
            self.poll_interval = DEFAULT_POLL_INTERVAL

        # Long polling: сервер сам ждёт обновление до 25 с. Без него цикл
        # молотил getUpdates каждые poll_interval секунд впустую.
        raw_long_poll = _extra_or_secret(extra, "long_poll", "YANDEX_MESSENGER_LONG_POLL")
        self.long_poll = _bool_option(raw_long_poll, True, name="YANDEX_MESSENGER_LONG_POLL")
        raw_lp_timeout = _extra_or_secret(
            extra, "long_poll_timeout", "YANDEX_MESSENGER_LONG_POLL_TIMEOUT"
        )
        try:
            self.long_poll_timeout = (
                min(DEFAULT_LONG_POLL_TIMEOUT, max(1.0, float(raw_lp_timeout)))
                if raw_lp_timeout not in (None, "")
                else DEFAULT_LONG_POLL_TIMEOUT
            )
        except (TypeError, ValueError):
            self.long_poll_timeout = DEFAULT_LONG_POLL_TIMEOUT

        # Голосовые приходят обычным файлом с audio/*: без этого STT не включается.
        raw_audio = _extra_or_secret(extra, "audio_as_voice", "YANDEX_MESSENGER_AUDIO_AS_VOICE")
        self.audio_as_voice = _bool_option(raw_audio, True, name="YANDEX_MESSENGER_AUDIO_AS_VOICE")

        # Закреплённая палитра команд: голая /commands превращается в кнопки.
        raw_palette = _extra_or_secret(extra, "command_palette", "YANDEX_MESSENGER_COMMAND_PALETTE")
        self.command_palette = _bool_option(raw_palette, True, name="YANDEX_MESSENGER_COMMAND_PALETTE")
        # Реакции: бот ставит и получает их (настройку включаем в connect()).
        raw_reactions = _extra_or_secret(extra, "reactions", "YANDEX_MESSENGER_REACTIONS")
        self.reactions = _bool_option(raw_reactions, True, name="YANDEX_MESSENGER_REACTIONS")

        # Отладка: складывать сырые апдейты в файл (JSON Lines). Нужно, чтобы
        # разбирать формы, которых нет в документации (например, пересылки).
        self.dump_updates = str(
            _extra_or_secret(extra, "dump_updates", "YANDEX_MESSENGER_DUMP_UPDATES") or ""
        ).strip()

        raw_pin = _extra_or_secret(extra, "palette_pin", "YANDEX_MESSENGER_PALETTE_PIN")
        self.palette_pin = _bool_option(raw_pin, True, name="YANDEX_MESSENGER_PALETTE_PIN")

        # Внешний портал: кто из Мессенджера имеет доступ к агенту.
        self.auth_url = str(
            _extra_or_secret(extra, "auth_url", "YANDEX_MESSENGER_AUTH_URL") or ""
        ).rstrip("/")
        self.auth_service_token = str(
            _extra_or_secret(extra, "auth_service_token", "YANDEX_MESSENGER_AUTH_SERVICE_TOKEN") or ""
        ).strip()
        allow_raw = str(_extra_or_secret(extra, "allowed_users", "YANDEX_MESSENGER_ALLOWED_USERS") or "")
        # Аварийный список: если auth-service лежит, эти люди всё равно должны
        # достучаться до агента. Штатно доступ решает портал (guid в карточке).
        self.env_allow = {part.strip().lower() for part in allow_raw.split(",") if part.strip()}
        # Реестр ботов в портале: slug бота в реестре + источник конфига.
        self.bot_slug = str(
            _extra_or_secret(extra, "bot_slug", "YANDEX_MESSENGER_BOT_SLUG") or ""
        ).strip()
        self._runtime_refreshed_at = 0.0
        self._registry_disabled = False
        self._runtime_task: Optional[asyncio.Task] = None

        self._portal_cache: dict[str, tuple[float, Optional[dict]]] = {}
        self._deny_sent: dict[str, float] = {}
        # Callback payload is untrusted. Keep the authorized action server-side;
        # buttons carry only a short-lived, single-use opaque reference.
        self._button_actions: dict[str, tuple[float, str, str, dict[str, Any]]] = {}
        # The approval prompt has a destination but no requester field. Use only
        # the peer observed on authenticated private updates, never the last
        # speaker in a shared chat. An empty value marks conflicting evidence.
        self._approval_dm_peers: dict[str, str] = {}

        self._client: Optional["httpx.AsyncClient"] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._dedup = MessageDeduplicator(max_size=4000, ttl_seconds=3600)
        #: offset живёт в файле профиля: getUpdates стирает всё, что ниже него.
        self._state_path = get_hermes_home() / STATE_FILE
        self._offset = self._load_offset()
        self._chat_meta: dict[str, dict[str, str]] = {}
        #: когда последний раз тянули /chats/get/ (имена чатов меняются редко)
        self._chat_list_at: float = 0.0
        self.bot_login: Optional[str] = None
        self.bot_id: Optional[str] = None

    # ── состояние опроса ────────────────────────────────────────────────────

    def _load_offset(self) -> int:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return max(0, int(data.get("offset") or 0))
        except FileNotFoundError:
            return 0
        except Exception as exc:  # noqa: BLE001 — битый файл не должен блокировать старт
            logger.warning("yandex_messenger: не удалось прочитать offset (%s), начинаем с 0", exc)
            return 0

    def _save_offset(self) -> None:
        try:
            path = self._state_path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"offset": self._offset}), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("yandex_messenger: не удалось сохранить offset: %s", exc)

    # ── HTTP ────────────────────────────────────────────────────────────────

    def _headers(self) -> dict[str, str]:
        if self._registry_disabled or not self.token:
            raise YandexApiError("бот отключён или токен не задан", status=403)
        return {"Authorization": f"OAuth {self.token}"}

    async def _api_get(self, path: str, params: Optional[dict] = None) -> dict:
        assert self._client is not None
        resp = await self._client.get(
            f"{self.api_url}{path}", params=params or {}, headers=self._headers()
        )
        return self._decode(resp, path)

    async def _api_post(self, path: str, payload: Optional[dict] = None) -> dict:
        assert self._client is not None
        resp = await self._client.post(
            f"{self.api_url}{path}", json=payload or {}, headers=self._headers()
        )
        return self._decode(resp, path)

    async def _api_post_file(
        self, path: str, data: dict[str, str], field: str, file_path: Path
    ) -> dict:
        assert self._client is not None
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        with open(file_path, "rb") as handle:
            files = {field: (file_path.name, handle.read(), mime)}
        resp = await self._client.post(
            f"{self.api_url}{path}", data=data, files=files, headers=self._headers()
        )
        return self._decode(resp, path)

    @staticmethod
    def _decode(resp: "httpx.Response", path: str) -> dict:
        status = int(getattr(resp, "status_code", 0) or 0)
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001 — не-JSON ответ внешней стороны
            data = None
        if not (200 <= status < 300) or not isinstance(data, dict) or data.get("ok") is not True:
            # Никогда не возвращаем upstream description/text: прокси может
            # вложить туда OAuth-токен, URL с ключом или приватный ответ.
            raise YandexApiError(f"{path}: HTTP {status} (Bot API error)", status=status)
        return data

    # ── входящие вложения ───────────────────────────────────────────────────

    async def _fetch_file_bytes(self, file_id: str) -> tuple[bytes, str]:
        """Байты вложения по ``file_id``.

        Тело запроса — **JSON**: form-encoded API отбивает 415 ``invalid_request``
        (проверено на живом боте). Успех — 200 и сырые байты с настоящим
        ``content-type``, а не JSON-обёртка.
        """
        assert self._client is not None
        async with self._client.stream(
            "POST", f"{self.api_url}/messages/getFile/",
            json={"file_id": file_id}, headers=self._headers(),
        ) as resp:
            if resp.status_code != 200:
                raise YandexApiError(
                    f"/messages/getFile/: HTTP {resp.status_code}", status=resp.status_code,
                )
            headers = resp.headers or {}
            declared = int(headers.get("content-length") or 0)
            if declared > MAX_ATTACHMENT_BYTES:
                raise YandexApiError("/messages/getFile/: файл слишком большой")
            data = bytearray()
            async for chunk in resp.aiter_bytes():
                if len(data) + len(chunk) > MAX_ATTACHMENT_BYTES:
                    raise YandexApiError("/messages/getFile/: файл слишком большой")
                data.extend(chunk)
            if not data:
                raise YandexApiError("/messages/getFile/: пустой ответ")
            mime = str(headers.get("content-type") or "").split(";")[0].strip()
            return bytes(data), mime or "application/octet-stream"

    async def _download_attachment(self, item: dict[str, Any]) -> dict[str, Any]:
        """Скачать одно вложение и закешировать.

        Возвращает словарь-результат. Исключения не пробрасываются: одно битое
        вложение не должно рвать сообщение целиком.
        """
        name = item.get("name") or "вложение"
        label = f"пересланное вложение: {name}" if item.get("forwarded") else f"вложение: {name}"
        declared = _as_int(item.get("size"))
        if declared > MAX_ATTACHMENT_BYTES:
            logger.warning(
                "yandex_messenger: %s — %s байт, больше лимита %s",
                name, declared, MAX_ATTACHMENT_BYTES,
            )
            return {"note": f"[{label} — слишком большое, не скачано]"}
        try:
            data, mime = await self._fetch_file_bytes(str(item["file_id"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("yandex_messenger: вложение %s не скачано (%s)", name, exc)
            return {"note": f"[{label} — не удалось скачать]"}
        if len(data) > MAX_ATTACHMENT_BYTES:
            logger.warning(
                "yandex_messenger: %s — %s байт после скачивания, больше лимита",
                name, len(data),
            )
            return {"note": f"[{label} — слишком большое, не сохранено]"}
        try:
            cached = await cache_media_bytes_async(
                data,
                filename=name,
                mime_type=mime,
                default_kind=str(item.get("kind") or "document"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("yandex_messenger: вложение %s не сохранено (%s)", name, exc)
            cached = None
        if cached is None:
            return {"note": f"[{label} — не удалось сохранить]"}
        return {
            "path": cached.path,
            "media_type": cached.media_type,
            "kind": cached.kind,
            "note": cached.context_note(),
        }

    async def _collect_attachments(
        self, attachments: list[dict[str, Any]]
    ) -> tuple[list[str], list[str], list[str], Optional[str]]:
        """Скачать вложения параллельно и разложить их в поля события.

        Возвращает ``(media_urls, media_types, notes, first_kind)``. Порядок
        результатов — порядок вложений в обновлении. Параллелизм ограничен:
        галерея из десяти фото — это десять запросов и до 250 МБ.
        """
        if not attachments:
            return [], [], [], None
        overflow = max(0, len(attachments) - 10)
        attachments = attachments[:10]
        semaphore = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)

        async def limited(item: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                return await self._download_attachment(item)

        results = await asyncio.gather(*(limited(item) for item in attachments))

        paths = [r["path"] for r in results if r.get("path")]
        types = [r["media_type"] for r in results if r.get("path")]
        notes = [r["note"] for r in results if r.get("note")]
        if overflow:
            notes.append(f"[{overflow} вложений не обработаны: лимит 10 на сообщение]")
        first_kind = next((r["kind"] for r in results if r.get("path")), None)
        return paths, types, notes, first_kind

    # ── жизненный цикл ──────────────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if httpx is None:
            logger.error("yandex_messenger: httpx не установлен")
            return False
        # Клиент нужен уже для запроса runtime-конфига: создаём один раз.
        self._client = httpx.AsyncClient(
            timeout=max(HTTP_TIMEOUT, self.long_poll_timeout + 10.0)
        )
        if self.bot_slug:
            try:
                await self._load_runtime()
            except Exception as exc:  # noqa: BLE001 — ниже упадём в env-токен или в отказ
                logger.warning("yandex_messenger: реестр ботов недоступен (%s)", exc)
        if not self.token:
            logger.error(
                "yandex_messenger: не задан токен: ни в реестре (%s), ни в "
                "YANDEX_MESSENGER_TOKEN",
                self.bot_slug or "slug не задан",
            )
            await self._close_client()
            return False
        try:
            info = await self._api_get("/self/get")
        except Exception as exc:  # noqa: BLE001
            logger.error("yandex_messenger: бот не отвечает (%s) — проверьте токен", exc)
            await self._close_client()
            return False

        self.bot_login = info.get("login")
        self.bot_id = info.get("id")

        # Флаг живёт на стороне бота, поэтому выставляем его явно в обе стороны:
        # иначе YANDEX_MESSENGER_REACTIONS=false не выключит то, что было включено.
        await self._sync_reaction_settings(self.reactions)
        if info.get("webhook_url"):
            logger.warning(
                "yandex_messenger: у бота задан webhook_url — getUpdates не будет "
                "отдавать обновления, пока вебхук не сброшен"
            )

        # Один бот — один процесс: два шлюза с одним токеном съедят обновления друг друга.
        if not self._acquire_platform_lock(
            "yandex_messenger", self.bot_id or self.bot_login or "bot", "Yandex Messenger bot token"
        ):
            await self._close_client()
            return False

        self._mark_connected()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="yandex-messenger-poll")
        if self.bot_slug:
            self._runtime_task = asyncio.create_task(
                self._heartbeat_loop(), name="yandex-messenger-heartbeat"
            )
        mode = (
            f"long polling, timeout {self.long_poll_timeout:.0f} с"
            if self.long_poll
            else f"опрос каждые {self.poll_interval:.1f} с"
        )
        logger.info(
            "yandex_messenger: подключён как @%s (offset=%s, %s)",
            self.bot_login, self._offset, mode,
        )
        return True

    async def disconnect(self) -> None:
        hb, self._runtime_task = self._runtime_task, None
        if hb is not None:
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb
        task, self._poll_task = self._poll_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self._close_client()
        self._mark_disconnected()
        logger.info("yandex_messenger: отключён")

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass

    # ── приём обновлений ────────────────────────────────────────────────────

    async def _poll_loop(self) -> None:
        backoff_index = 0
        while True:
            if self._registry_disabled:
                await asyncio.sleep(5.0)
                continue
            try:
                updates = await self._fetch_updates()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сеть/5xx: ждём и пробуем снова
                delay = RETRY_BACKOFF[min(backoff_index, len(RETRY_BACKOFF) - 1)]
                backoff_index += 1
                logger.warning("yandex_messenger: опрос не удался (%s), повтор через %.0f с", exc, delay)
                await asyncio.sleep(delay)
                continue

            backoff_index = 0
            if not updates:
                # Long polling уже выждал на сервере; мгновенный пустой ответ
                # (сервер вправе вернуться раньше) не должен крутить цикл вхолостую.
                await asyncio.sleep(1.0 if self.long_poll else self.poll_interval)
                continue

            for update in updates:
                if self._registry_disabled:
                    break  # registry revoked the bot while a batch was in flight
                try:
                    await self._handle_update(update)
                except Exception:  # noqa: BLE001 — одно битое обновление не роняет цикл
                    logger.exception("yandex_messenger: обновление не обработано")
                finally:
                    self._advance(update)

    async def _fetch_updates(self) -> list[dict]:
        params: dict[str, Any] = {"limit": DEFAULT_LIMIT, "offset": self._offset}
        if self.long_poll and self.long_poll_timeout > 0:
            params["timeout"] = int(self.long_poll_timeout)
        data = await self._api_get("/messages/getUpdates", params)
        updates = data.get("updates") or []
        return [u for u in updates if isinstance(u, dict)]

    def _advance(self, update: dict) -> None:
        """Сдвинуть offset и сохранить: getUpdates стирает всё, что ниже него."""
        try:
            update_id = int(update.get("update_id"))
        except (TypeError, ValueError):
            return
        if update_id >= self._offset:
            self._offset = update_id + 1
            self._save_offset()

    # ── конфиг из реестра ботов портала ─────────────────────────────────────

    def _instance_slug(self) -> str:
        """Имя инстанса для портала: профиль Hermes + хост, стабильно между стартами."""
        profile = (os.environ.get("HERMES_PROFILE") or "default").strip() or "default"
        return f"{profile}@{socket.gethostname()}"

    async def _load_runtime(self) -> bool:
        """Забрать токен и настройки бота из реестра. False — остаёмся на env."""
        if not (self.bot_slug and self.auth_url):
            return False
        headers = {"X-Service-Token": self.auth_service_token} if self.auth_service_token else {}
        assert self._client is not None
        resp = await self._client.get(
            f"{self.auth_url}/bots/{self.bot_slug}/runtime", headers=headers
        )
        if resp.status_code in (401, 403, 404, 409):
            # Explicitly denied, removed or disabled by the registry: never fall back
            # to an env token or keep using a stale token after a refresh.
            self._registry_disabled = True
            self.token = ""
            self._runtime_refreshed_at = asyncio.get_running_loop().time()
            logger.warning("yandex_messenger: бот %s удалён или выключен в реестре", self.bot_slug)
            return False
        if resp.status_code != 200:
            logger.warning(
                "yandex_messenger: реестр ботов не отдал конфиг для %s (HTTP %s)",
                self.bot_slug, resp.status_code,
            )
            return False
        data = resp.json() or {}
        token = str(data.get("token") or "").strip()
        if not token:
            logger.warning("yandex_messenger: в реестре у %s пустой токен", self.bot_slug)
            return False
        if token != self.token:
            logger.info("yandex_messenger: токен для %s подтянут из реестра", self.bot_slug)
        self.token = token
        self._registry_disabled = False
        settings = data.get("settings") or {}
        interval = settings.get("poll_interval") if isinstance(settings, dict) else None
        try:
            if interval:
                self.poll_interval = max(0.5, float(interval))
        except (TypeError, ValueError):
            pass
        self._runtime_refreshed_at = asyncio.get_running_loop().time()
        return True

    async def _heartbeat_loop(self) -> None:
        """Отмечаться в портале: кто крутит бота. Тихо живёт рядом с опросом."""
        while True:
            try:
                if self.bot_slug and self.auth_url:
                    headers = {"X-Service-Token": self.auth_service_token} if self.auth_service_token else {}
                    payload = {
                        "instance": self._instance_slug(),
                        "host": socket.gethostname(),
                        "profile": (os.environ.get("HERMES_PROFILE") or "default"),
                        "version": getattr(self, "bot_login", None),
                    }
                    assert self._client is not None
                    await self._client.post(
                        f"{self.auth_url}/bots/{self.bot_slug}/heartbeat",
                        json=payload, headers=headers,
                    )
                # Токен могли перевыпустить: раз в 10 минут перечитываем конфиг.
                now = asyncio.get_running_loop().time()
                if self.bot_slug and now - self._runtime_refreshed_at > 600.0:
                    await self._load_runtime()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — портал не должен ронять бота
                logger.debug("yandex_messenger: heartbeat не прошёл: %s", exc)
            await asyncio.sleep(120.0)

    async def _portal_user(self, guid: str) -> Optional[dict]:
        """Кто это во внешнем портале по guid Мессенджера (None — не привязан).

        Кэш 60 с: человек пишет серию сообщений, а ходить в auth-service на
        каждое — лишний круг. Отзыв доступа укладывается в минуту.
        """
        if not self.auth_url:
            return None
        now = asyncio.get_running_loop().time()
        cached = self._portal_cache.get(guid)
        if cached is not None and now - cached[0] < 60.0:
            return cached[1]

        headers = {"X-Service-Token": self.auth_service_token} if self.auth_service_token else {}
        assert self._client is not None
        resp = await self._client.get(
            f"{self.auth_url}/users/by-messenger/{guid}", headers=headers
        )
        if resp.status_code == 404:
            user = None
        elif resp.status_code == 200:
            payload = resp.json()
            user = payload if isinstance(payload, dict) else None
        else:
            # 401/403/5xx — не «нет доступа», а «не смогли проверить». Пробрасываем:
            # fail-closed, но в лог с причиной, чтобы не молчать.
            raise YandexApiError(
                f"auth-service {resp.status_code}", status=resp.status_code
            )
        self._portal_cache[guid] = (now, user)
        return user

    async def _notify_denied(self, chat_id: str, text: str) -> None:
        """Один отказ в час на чат: иначе бот спамит человеку, которого не пустил."""
        now = asyncio.get_running_loop().time()
        last = self._deny_sent.get(chat_id)
        if last is not None and now - last < 3600.0:
            return
        self._deny_sent[chat_id] = now
        try:
            await self.send(chat_id, text)
        except Exception:  # noqa: BLE001 — отказ не должен ронять цикл
            logger.debug("yandex_messenger: не удалось отправить отказ", exc_info=True)

    async def _sender_allowed(
        self, sender: dict[str, Any], chat_type: str, chat_id: str = ""
    ) -> bool:
        """Тот же доступ, что и для сообщений: портал, потом аварийный список.

        Нужен именно здесь: кнопки подтверждения видны всему групповому чату, и
        без проверки чужой человек мог бы нажать «Разрешить» за владельца.
        """
        user_id = str(sender.get("id") or "").strip()
        if not user_id:
            return False
        if self.auth_url:
            try:
                portal_user = await self._portal_user(user_id)
            except YandexApiError as exc:
                if exc.status in (401, 403) or 400 <= exc.status < 500:
                    return False  # explicit portal denial, never emergency bypass
                logger.warning("yandex_messenger: портал недоступен (%s)", exc)
                return user_id.lower() in self.env_allow
            except Exception as exc:  # noqa: BLE001 — аварийный список только при недоступности
                logger.warning("yandex_messenger: портал недоступен при проверке доступа (%s)", exc)
                return user_id.lower() in self.env_allow
            # Явный отказ (404, блокировка, некорректный ответ) НЕ обходится
            # аварийным списком. is_active должен быть именно boolean true.
            return isinstance(portal_user, dict) and portal_user.get("is_active") is True
        if user_id.lower() in self.env_allow:
            return True
        # Без портала только положительный ответ Hermes может разрешить
        # побочный эффект (кнопку, скачивание, палитру). Unknown — отказ.
        return self._is_sender_authorized(user_id, chat_type, chat_id or None) is True

    def _issue_button_action(self, chat_id: str, name: str, payload: dict[str, Any]) -> dict:
        """Выдать одноразовую ссылку на действие, не доверяя payload из клиента."""
        now = time.monotonic()
        self._button_actions = {
            key: value for key, value in self._button_actions.items() if now - value[0] < 900
        }
        if len(self._button_actions) >= 1000:
            self._button_actions.pop(next(iter(self._button_actions)))
        nonce = uuid.uuid4().hex
        self._button_actions[nonce] = (now, chat_id, name, payload)
        return {"nonce": nonce}

    def _consume_button_action(self, chat_id: str, name: str, supplied: dict) -> Optional[dict]:
        nonce = supplied.get("nonce")
        if not isinstance(nonce, str) or not nonce:
            return None
        action = self._button_actions.pop(nonce, None)
        if action is None:
            return None
        created, origin_chat, expected_name, payload = action
        if time.monotonic() - created >= 900 or origin_chat != chat_id or expected_name != name:
            return None
        return payload

    async def _handle_bot_request(self, update: dict) -> None:
        """Кнопки с ``server_action``: молчаливое нажатие без сообщения в чате.

        Имена действий наши: ``approval`` (подтверждение команды) и
        ``clarify`` (ответ на вопрос агента). Незнакомое — в лог и мимо.
        """
        request = update.get("bot_request") or {}
        sender = update.get("from") or {}
        chat = update.get("chat") or {}
        chat_type = _CHAT_TYPES.get(str(chat.get("type") or ""), "group")
        chat_id = str(chat.get("id") or "").strip()
        if sender.get("robot") or not await self._sender_allowed(sender, chat_type, chat_id):
            logger.warning(
                "yandex_messenger: нажатие кнопки отклонено — пользователь %s не авторизован",
                sender.get("id"),
            )
            return
        action = request.get("server_action") or {}
        if not isinstance(action, dict):
            return
        name = str(action.get("name") or "")
        payload = action.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        if chat_type != "dm":
            logger.warning("yandex_messenger: server_action в групповом чате отклонён")
            return
        if name == "approval" and self._approval_dm_peer(chat_id) != str(sender.get("id")).strip():
            return
        payload = self._consume_button_action(chat_id, name, payload)
        if payload is None:
            logger.warning("yandex_messenger: неизвестная/просроченная кнопка отклонена")
            return
        if name == "approval":
            if (not payload.get("session_key") or not payload.get("request_id")
                    or payload.get("requester_id") != self._approval_dm_peer(chat_id)):
                return
            try:
                from tools.approval import resolve_gateway_approval

                resolved = resolve_gateway_approval(
                    str(payload.get("session_key") or ""),
                    str(payload.get("choice") or ""),
                    request_id=payload.get("request_id") or None,
                )
                logger.info("yandex_messenger: approval по кнопке — разрешено %s", resolved)
            except Exception:  # noqa: BLE001
                logger.warning("yandex_messenger: не удалось разрешить approval", exc_info=True)
        elif name == "clarify":
            try:
                from tools.clarify_gateway import resolve_gateway_clarify

                resolve_gateway_clarify(str(payload.get("clarify_id") or ""), str(payload.get("response") or ""))
            except Exception:  # noqa: BLE001
                logger.warning("yandex_messenger: не удалось разрешить clarify", exc_info=True)
        elif name == "clarify_other":
            try:
                from tools.clarify_gateway import mark_awaiting_text

                mark_awaiting_text(str(payload.get("clarify_id") or ""))
            except Exception:  # noqa: BLE001
                logger.warning("yandex_messenger: не удалось перевести clarify в текст", exc_info=True)
        else:
            logger.debug("yandex_messenger: неизвестное действие кнопки %r", name)

    async def send_buttons(
        self, chat_id: str, text: str, buttons: list[dict[str, Any]]
    ) -> SendResult:
        """Сообщение с кнопками. Элемент кнопки: ``{"title": str, "directives": [...]}``."""
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)
        chunks = _split_text(text)
        if not chunks:
            # API требует 1..6000 символов: пустой текст — 400 invalid_request.
            chunks = ["…"]
        sent_ids: list[str] = []
        try:
            for index, chunk in enumerate(chunks):
                keyboard = (
                    {"layout": "false", "buttons": buttons}
                    if index == len(chunks) - 1 and buttons
                    else None
                )
                payload = self._text_payload(chat_id, chunk, suggest_buttons=keyboard)
                data = await self._api_post("/messages/sendText/", payload)
                sent_ids.append(str(data.get("message_id")))
        except YandexApiError as exc:
            return SendResult(success=False, error=str(exc), retryable=exc.status >= 500)
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=str(exc), retryable=True)
        return SendResult(
            success=True,
            message_id=sent_ids[-1] if sent_ids else None,
            continuation_message_ids=tuple(sent_ids[:-1]),
        )

    async def send_command_palette(self, chat_id: str, *, chat_type: str = "dm") -> SendResult:
        """Закреплённое сообщение с кнопками команд.

        Кнопки ``send_message``: нажатие отправляет текст команды от имени
        пользователя, поэтому никакого своего диспетчера не нужно — команду
        обрабатывает штатный шлюз. ``persist`` держит клавиатуру, пока в чате
        есть новые сообщения.
        """
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)
        buttons = [
            {
                "title": label,
                "directives": [{"type": "send_message", "text": command}],
            }
            for label, command in COMMAND_PALETTE
        ]
        payload: dict[str, Any] = {
            **_send_target(chat_id),
            "text": "Управление агентом. Кнопки остаются в чате — можно нажимать в любой момент.",
            "payload_id": uuid.uuid4().hex,
            "suggest_buttons": {
                "layout": "true",
                "persist": True,
                "buttons": [buttons[i:i + 3] for i in range(0, len(buttons), 3)],
            },
        }
        try:
            data = await self._api_post("/messages/sendText/", payload)
        except YandexApiError as exc:
            return SendResult(success=False, error=str(exc), retryable=exc.status >= 500)
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=str(exc), retryable=True)

        message_id = data.get("message_id")
        if self.palette_pin and message_id:
            await self._pin_message(chat_id, message_id)
        return SendResult(success=True, message_id=str(message_id) if message_id else None)

    async def _pin_message(self, chat_id: str, message_id: Any) -> bool:
        """Закрепить палитру. В приватном чате бот может этого не уметь —
        тогда палитра просто остаётся обычным сообщением."""
        if self._client is None:
            return False
        try:
            await self._api_post(
                "/messages/pin/",
                {**_send_target(chat_id), "message_id": int(message_id)},
            )
            return True
        except Exception as exc:  # noqa: BLE001 — закрепление не критично
            logger.info("yandex_messenger: закрепить палитру не удалось (%s)", exc)
            return False

    async def _sync_reaction_settings(self, enabled: bool) -> None:
        """Привести настройку ``get_reactions`` на стороне бота к нашему значению."""
        try:
            await self._api_post("/self/update/", {"settings": {"get_reactions": bool(enabled)}})
        except Exception as exc:  # noqa: BLE001 — без реакций адаптер работает
            logger.warning(
                "yandex_messenger: настройка реакций не применена (get_reactions=%s): %s",
                bool(enabled), exc,
            )

    async def _handle_reaction(self, update: dict) -> None:
        """Реакция пользователя → хук ядра (``reaction:added`` / ``reaction:removed``)."""
        event = update.get("reaction") or {}
        if not isinstance(event, dict):
            return
        chat = update.get("chat") or {}
        sender = update.get("from") or {}
        reaction = event.get("reaction") or {}
        action = str(event.get("action") or "add")
        ctx = {
            "event_name": "reaction:added" if action == "add" else "reaction:removed",
            "platform": "yandex_messenger",
            "chat_id": str(chat.get("id") or ""),
            "chat_type": _CHAT_TYPES.get(str(chat.get("type") or ""), "group"),
            "message_id": event.get("message_id") or update.get("message_id"),
            "user_id": str(sender.get("id") or ""),
            "user_name": sender.get("display_name") or sender.get("login") or "",
            "reaction": str(reaction.get("name") or ""),
            "reaction_type": str(reaction.get("type") or ""),
            "raw": update,
        }
        if not sender.get("robot") and not await self._sender_allowed(
            sender, ctx["chat_type"], ctx["chat_id"]
        ):
            logger.debug(
                "yandex_messenger: реакция от постороннего %r проигнорирована", ctx["user_id"]
            )
            return
        handler = getattr(self, "_reaction_handler", None)
        if handler is None:
            logger.debug("yandex_messenger: реакция %r без обработчика", ctx["reaction"])
            return
        try:
            await handler(ctx)
        except Exception:  # noqa: BLE001 — реакция не повод рвать цикл
            logger.warning("yandex_messenger: обработчик реакции упал", exc_info=True)

    async def send_reaction(
        self, chat_id: str, message_id: Any, name: str = "like", *,
        remove: bool = False, thread_id: Optional[int] = None,
    ) -> bool:
        """Поставить (или снять) реакцию. Идемпотентно по документации."""
        if self._client is None:
            return False
        try:
            payload: dict[str, Any] = {
                **_send_target(chat_id),
                "message_id": int(message_id),
                "reaction": None if remove else {"type": "default_reaction", "name": str(name)},
            }
            if thread_id is not None:
                payload["thread_id"] = int(thread_id)
            await self._api_post("/messages/sendReaction/", payload)
            return True
        except Exception as exc:  # noqa: BLE001 — реакция не критична
            logger.warning("yandex_messenger: реакция не поставлена (%s)", exc)
            return False

    def _approval_dm_peer(self, chat_id: str) -> str:
        if (self._chat_meta.get(chat_id) or {}).get("type") != "dm":
            return ""
        return self._approval_dm_peers.get(chat_id, "")

    @staticmethod
    def _decline_approval(error: str) -> SendResult:
        # A structured decline tells Hermes not to fall back to /approve text
        # and to remove the pending request, rather than wait for its timeout.
        return SendResult(success=False, error=error, raw_response={"code": "egress_declined"})

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        requester_id = self._approval_dm_peer(prompt.chat_id)
        if not requester_id:
            return self._decline_approval("Approvals require a verified private chat")
        if not prompt.request_id:
            return self._decline_approval("Approval request_id missing")
        buttons = [
            {
                "title": str(label),
                "directives": [{
                    "type": "server_action",
                    "name": "approval",
                    "payload": self._issue_button_action(prompt.chat_id, "approval", {
                        "session_key": prompt.session_key,
                        "request_id": prompt.request_id,
                        "requester_id": requester_id,
                        "choice": choice,
                    }),
                }],
            }
            for label, choice, _style in prompt.actions
        ]
        return await self.send_buttons(prompt.chat_id, prompt.text, buttons)

    async def send_clarify(
        self, chat_id: str, question: str, choices: Optional[list], clarify_id: str,
        session_key: str, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Вопрос агента с вариантами — кнопками, свободный ответ — текстом."""
        if not choices:
            return await self.send(chat_id=chat_id, content=question, metadata=metadata)
        if (self._chat_meta.get(chat_id) or {}).get("type") == "group":
            return await super().send_clarify(
                chat_id=chat_id, question=question, choices=choices,
                clarify_id=clarify_id, session_key=session_key, metadata=metadata,
            )
        multi = False
        try:
            from tools.clarify_gateway import get_pending

            multi = bool(getattr(get_pending(clarify_id), "multi_select", False))
        except Exception:  # noqa: BLE001 — нет состояния, значит обычный выбор
            multi = False
        if multi:
            # Мультивыбор кнопками не выразить: пусть работает текстовый фолбэк.
            return await super().send_clarify(
                chat_id=chat_id, question=question, choices=choices,
                clarify_id=clarify_id, session_key=session_key, metadata=metadata,
            )
        lines = [question, ""]
        lines += [f"{index}. {choice}" for index, choice in enumerate(choices, start=1)]
        lines += ["", "Выбери кнопку ниже или ответь текстом."]
        buttons = [
            {
                "title": str(choice)[:64],
                "directives": [{
                    "type": "server_action",
                    "name": "clarify",
                    "payload": self._issue_button_action(
                        chat_id, "clarify", {"clarify_id": clarify_id, "response": str(choice)}
                    ),
                }],
            }
            for choice in choices
        ][:6]
        buttons.append({
            "title": "Другое",
            "directives": [{
                "type": "server_action",
                "name": "clarify_other",
                "payload": self._issue_button_action(
                    chat_id, "clarify_other", {"clarify_id": clarify_id}
                ),
            }],
        })
        return await self.send_buttons(chat_id, "\n".join(lines), buttons)

    async def _ensure_chat_title(self, chat_id: str, chat_type: str) -> None:
        """Имя чата из ``/chats/get/`` — иначе в сессиях и заголовках был chat_id.

        Список тянем не чаще CHAT_LIST_TTL: он меняется редко, а вызов идёт из
        горячего пути входящего сообщения.
        """
        known = self._chat_meta.get(chat_id) or {}
        if known.get("name") and known["name"] != chat_id:
            return
        if self._chat_list_at and time.monotonic() - self._chat_list_at < CHAT_LIST_TTL:
            self._chat_meta.setdefault(chat_id, {"type": chat_type, "name": chat_id})
            return
        self._chat_list_at = time.monotonic()
        try:
            # Сообщение ждёт этот запрос: имя чата не стоит задержки в 10 с.
            data = await asyncio.wait_for(
                self._api_get("/chats/get/", {"limit": 1000}), timeout=CHAT_LIST_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 — имя чата не повод терять сообщение
            logger.debug("yandex_messenger: список чатов недоступен (%s)", exc)
            self._chat_meta.setdefault(chat_id, {"type": chat_type, "name": chat_id})
            return
        for item in data.get("data") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            cid = str(item["id"])
            self._chat_meta[cid] = {
                "type": _CHAT_TYPES.get(str(item.get("type") or ""), "group"),
                "name": str(item.get("title") or cid),
            }
        self._chat_meta.setdefault(chat_id, {"type": chat_type, "name": chat_id})

    def _dump_update(self, update: dict) -> None:
        """Одна строка JSON на апдейт — для разбора недокументированных форм."""
        try:
            path = Path(self.dump_updates).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            # Сырые обновления содержат сообщения даже от отказанных людей.
            # Не следуем symlink; файл владельца доступен только владельцу.
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600
            )
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps(update, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 — отладка не должна ломать приём
            logger.warning("yandex_messenger: дамп апдейта не записан (%s)", exc)

    async def _handle_update(self, update: dict) -> None:
        if self.dump_updates:
            self._dump_update(update)

        # Реакции и изменения состава чата приходят только при включённых
        # флагах бота и агенту сейчас не нужны.
        if update.get("reaction"):
            await self._handle_reaction(update)
            return
        if update.get("chat_members_update"):
            return  # состав чата агенту сейчас не нужен

        # Нажатие кнопки с директивой server_action: сообщения в чате нет,
        # приходит только bot_request — его надо развести на действия Hermes.
        if update.get("bot_request"):
            await self._handle_bot_request(update)
            return

        sender = update.get("from") or {}
        if sender.get("robot"):
            return  # свои же сообщения бота и других роботов не отвечаем

        text = _update_text(update)
        attachments = _update_attachments(update)
        if not text and not attachments:
            return

        chat = update.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        if not chat_id:
            return

        message_id = update.get("message_id")
        dedup_key = f"{chat_id}:{message_id}"
        if self._dedup.is_duplicate(dedup_key):
            return

        chat_type = _CHAT_TYPES.get(str(chat.get("type") or ""), "group")
        user_name = sender.get("display_name") or sender.get("login") or None
        # Auth before chat lookup, palette, or network/file downloads. The
        # gateway's later admission check alone is too late for side effects.
        sender_id = str(sender.get("id") or "").strip()
        if not await self._sender_allowed(sender, chat_type, chat_id):
            if self.auth_url:
                await self._notify_denied(chat_id, "Доступ к агенту не выдан или проверка недоступна.")
            return
        if chat_type == "dm":
            if self._approval_dm_peers.setdefault(chat_id, sender_id) != sender_id:
                self._approval_dm_peers[chat_id] = ""
        elif chat_id in self._approval_dm_peers:
            self._approval_dm_peers[chat_id] = ""
        await self._ensure_chat_title(chat_id, chat_type)
        role_authorized = bool(self.auth_url)

        # Палитра команд: голая /commands → кнопки вместо простыни текста.
        # С аргументами (например, /commands 2) отдаём штатному шлюзу.
        if self.command_palette and text.strip() == "/commands":
            await self.send_command_palette(chat_id, chat_type=chat_type)
            return

        # Вложения качаем после проверки доступа: отказанному пользователю
        # скачивать файлы незачем.
        media_urls: list[str] = []
        media_types: list[str] = []
        first_kind: Optional[str] = None
        if attachments:
            media_urls, media_types, attachment_notes, first_kind = await self._collect_attachments(
                attachments
            )
            if attachment_notes:
                text = "\n".join(
                    part for part in (text, *attachment_notes) if part
                ).strip()

        message_type = self._message_type_for_kind(first_kind) if media_urls else MessageType.TEXT

        # build_source() — публичный шов базового класса: он же штампует профиль
        # под маршрутизацию, поэтому свой SessionSource собирать не нужно.
        source = self.build_source(
            chat_id=chat_id,
            chat_name=(
                (self._chat_meta.get(chat_id) or {}).get("name") or chat_id
                if chat_type != "dm"
                else (user_name or (self._chat_meta.get(chat_id) or {}).get("name") or chat_id)
            ),
            chat_type=chat_type,
            user_id=sender.get("id"),
            user_name=user_name,
            message_id=str(message_id) if message_id is not None else None,
            is_bot=bool(sender.get("robot")),
            role_authorized=role_authorized,
        )
        event = MessageEvent(
            text=text,
            message_type=message_type,
            user_id=sender.get("id"),
            user_name=user_name,
            source=source,
            raw_message=update,
            message_id=str(message_id) if message_id is not None else None,
            platform_update_id=int(update.get("update_id") or 0) or None,
            media_urls=media_urls,
            media_types=media_types,
            media_text_inlined=[False] * len(media_urls),
            # metadata не передаём: ядро (gateway/session_envelope.py::_native_metadata)
            # пропускает произвольный metadata только от WhatsApp, для остальных платформ
            # событие отбрасывается с «Native admission refused: invalid_params (metadata)».
            # Сырые данные и так лежат в raw_message и source.
            metadata=None,
        )
        # The queue can exist before the prompt is rendered; do not let typed
        # commands in a shared chat reach Hermes's session-wide resolver.
        if event.get_command() in {"approve", "deny"} and (
            chat_type != "dm" or self._approval_dm_peer(chat_id) != sender_id
        ):
            return
        await self.handle_message(event)

    # ── отправка ────────────────────────────────────────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        if (metadata or {}).get("is_approval_prompt") and not self._approval_dm_peer(chat_id):
            return self._decline_approval("Approvals require a verified private chat")
        chunks = _split_text(content)
        if not chunks:
            return SendResult(success=False, error="пустое сообщение")
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)

        sent_ids: list[str] = []
        try:
            flags = self._message_flags(metadata)
            quote = flags.pop("reply_quote", None)
            for index, chunk in enumerate(chunks):
                chunk_flags = dict(flags)
                if quote and _send_reply_target(reply_to, index):
                    chunk_flags["reply_quote"] = quote
                elif quote and index == 0:
                    logger.debug(
                        "yandex_messenger: reply_quote без числового reply_to (%r) — пропущен",
                        reply_to,
                    )
                payload = self._text_payload(
                    chat_id,
                    chunk,
                    reply_to=reply_to if index == 0 else None,
                    flags=chunk_flags,
                )
                data = await self._api_post("/messages/sendText/", payload)
                sent_ids.append(str(data.get("message_id")))
        except YandexApiError as exc:
            return SendResult(
                success=False, error=str(exc),
                retryable=not sent_ids and (exc.status == 429 or exc.status >= 500),
                continuation_message_ids=tuple(sent_ids),
                raw_response={"sent_message_ids": sent_ids} if sent_ids else None,
            )
        except Exception as exc:  # noqa: BLE001
            return SendResult(
                success=False, error=str(exc), retryable=not sent_ids,
                continuation_message_ids=tuple(sent_ids),
                raw_response={"sent_message_ids": sent_ids} if sent_ids else None,
            )

        return SendResult(
            success=True,
            message_id=sent_ids[-1] if sent_ids else None,
            continuation_message_ids=tuple(sent_ids[:-1]),
        )

    @staticmethod
    def _text_payload(
        chat_id: str,
        text: str,
        *,
        reply_to: Optional[str] = None,
        message_id: Optional[Any] = None,
        suggest_buttons: Optional[dict[str, Any]] = None,
        flags: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Тело `sendText` в одном месте: и отправка, и правка, и кнопки.

        `payload_id` защищает от дубля при повторе после таймаута; `message_id`
        превращает вызов в правку.
        """
        payload: dict[str, Any] = {
            **_send_target(chat_id),
            "text": text,
            "payload_id": uuid.uuid4().hex,
        }
        if message_id is not None:
            payload["message_id"] = int(message_id)
        if reply_to and str(reply_to).isdigit():
            payload["reply_message_id"] = int(reply_to)
        if suggest_buttons:
            payload["suggest_buttons"] = suggest_buttons
        if flags:
            payload.update(flags)
        return payload

    @staticmethod
    def _message_flags(metadata: Optional[dict[str, Any]]) -> dict[str, Any]:
        """Флаги сообщения из metadata: важность, тишина, разворот ссылок, тред."""
        if not isinstance(metadata, dict):
            return {}
        flags: dict[str, Any] = {}
        for key in ("important", "disable_notification", "disable_web_page_preview"):
            if key in metadata:
                flags[key] = bool(metadata[key])
        raw_thread = metadata.get("thread_id")
        if raw_thread:
            try:
                flags["thread_id"] = int(raw_thread)
            except (TypeError, ValueError):
                logger.warning(
                    "yandex_messenger: thread_id=%r не число — параметр пропущен", raw_thread
                )
        quote = metadata.get("reply_quote")
        if quote:
            # Цитата допустима только вместе с reply_message_id — решает вызывающий.
            flags["reply_quote"] = str(quote)
        return flags

    def _message_type_for_kind(self, kind: Optional[str]) -> MessageType:
        """Вид вложения → тип события. Голосовые идут как audio/* и должны
        попадать в VOICE, иначе STT Hermes их не трогает (AUDIO = файл)."""
        if kind == "image":
            return MessageType.PHOTO
        if kind == "audio":
            return MessageType.VOICE if self.audio_as_voice else MessageType.AUDIO
        if kind == "video":
            return MessageType.VIDEO
        return MessageType.DOCUMENT

    async def edit_message(
        self, chat_id: str, message_id: str, content: str, *, finalize: bool = False
    ) -> SendResult:
        """Правка сообщения: у Яндекса это sendText с ``message_id``."""
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)
        # `finalize` у Яндекса ни на что не влияет: правка одна и та же —
        # редактируем текст по message_id. Параметр в сигнатуре ради базового класса.
        try:
            data = await self._api_post(
                "/messages/sendText/",
                self._text_payload(chat_id, content, message_id=message_id),
            )
        except YandexApiError as exc:
            return SendResult(success=False, error=str(exc), retryable=exc.status >= 500)
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=str(exc), retryable=True)
        return SendResult(success=True, message_id=str(data.get("message_id") or message_id))

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Удалить своё сообщение: ``POST /messages/delete/``."""
        if self._client is None:
            return False
        try:
            await self._api_post(
                "/messages/delete/",
                {**_send_target(chat_id), "message_id": int(message_id)},
            )
            return True
        except Exception as exc:  # noqa: BLE001 — удаление не критично для хода
            logger.warning("yandex_messenger: не удалось удалить %s (%s)", message_id, exc)
            return False

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """В Bot API Яндекс Мессенджера нет индикатора «печатает» — молчим."""
        return None

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        return await self._send_attachment(chat_id, image_url, "image", "/messages/sendImage/", caption)

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        return await self._send_attachment(chat_id, file_path, "document", "/messages/sendFile/", caption)

    async def _send_attachment(
        self, chat_id: str, path: str, field: str, endpoint: str, caption: Optional[str]
    ) -> SendResult:
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)
        local = Path(str(path))
        if not local.is_file():
            return SendResult(success=False, error=f"файл не найден: {path}")
        try:
            data = await self._api_post_file(endpoint, _send_target(chat_id), field, local)
        except YandexApiError as exc:
            return SendResult(success=False, error=str(exc), retryable=exc.status >= 500)
        except Exception as exc:  # noqa: BLE001
            return SendResult(success=False, error=str(exc), retryable=True)
        if caption:
            # У sendImage/sendFile нет подписи — отправляем отдельным сообщением.
            await self.send(chat_id, caption)
        return SendResult(success=True, message_id=str(data.get("message_id")))

    async def _load_image(self, source: str) -> tuple[bytes, str, str]:
        """Картинка из файла или по URL → (байты, имя, mime)."""
        raw = str(source or "").strip()
        if raw.startswith("file://"):
            raw = raw[len("file://"):]
        if raw.startswith(("http://", "https://")):
            # Не загружаем URL через Bot API-клиент: он не защищён от SSRF.
            # Ядро проверяет DNS/IP и каждый редирект, читает поток с лимитом.
            from gateway.platforms.base import cache_image_from_url
            from tools.url_safety import is_safe_url

            if not is_safe_url(raw):
                raise YandexApiError("небезопасный URL картинки")
            cached = Path(await cache_image_from_url(raw, retries=0))
            if not cached.is_file() or cached.stat().st_size > MAX_ATTACHMENT_BYTES:
                raise YandexApiError("картинка слишком большая или не сохранена")
            data = cached.read_bytes()
            name = Path(raw.split("?", 1)[0]).name or "image.jpg"
        else:
            path = Path(raw)
            if not path.is_file():
                raise YandexApiError(f"файл не найден: {source}")
            if path.stat().st_size > MAX_ATTACHMENT_BYTES:
                raise YandexApiError(
                    f"картинка слишком большая: {path.stat().st_size} байт "
                    f"(лимит {MAX_ATTACHMENT_BYTES})"
                )
            data = path.read_bytes()
            name = path.name
        if not data:
            raise YandexApiError(f"пустая картинка: {source}")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise YandexApiError(f"картинка слишком большая: {len(data)} байт")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return data, name, mime

    async def send_multiple_images(
        self, chat_id: str, images: list[tuple[str, str]],
        metadata: Optional[dict[str, Any]] = None, human_delay: float = 0.0,
    ) -> SendResult:
        """Альбом через ``sendGallery``: до ``MAX_GALLERY_IMAGES`` картинок за запрос.

        ``human_delay`` не используется — паузы между отдельными сообщениями здесь
        нет, альбом уходит одним запросом (батчи идут подряд).
        Частичный провал не скрывается: успех остаётся истинным, но перечень
        отброшенных картинок уходит в ``raw_response["partial_failures"]``.
        """
        if self._client is None:
            return SendResult(success=False, error="Not connected", retryable=True)
        if not images:
            return SendResult(success=False, error="нет картинок")
        files: list[tuple[str, tuple[str, bytes, str]]] = []
        failures: list[str] = []
        for source, _alt in images:
            try:
                data, name, mime = await self._load_image(source)
            except Exception as exc:  # noqa: BLE001 — одна битая картинка не рвёт альбом
                failures.append(f"{source}: {exc}")
                continue
            files.append(("images", (name, data, mime)))
        if not files:
            return SendResult(success=False, error="; ".join(failures) or "нет картинок")
        sent_ids: list[str] = []
        for start in range(0, len(files), MAX_GALLERY_IMAGES):
            batch = files[start:start + MAX_GALLERY_IMAGES]
            try:
                resp = await self._client.post(
                    f"{self.api_url}/messages/sendGallery/",
                    data=_send_target(chat_id),
                    files=batch,
                    headers=self._headers(),
                )
                data = self._decode(resp, "/messages/sendGallery/")
            except YandexApiError as exc:
                failures.append(f"альбом {start // MAX_GALLERY_IMAGES + 1}: {exc}")
                if not sent_ids:
                    return SendResult(success=False, error=str(exc), retryable=exc.status >= 500)
                break
            except Exception as exc:  # noqa: BLE001
                failures.append(f"альбом {start // MAX_GALLERY_IMAGES + 1}: {exc}")
                if not sent_ids:
                    return SendResult(success=False, error=str(exc), retryable=True)
                break
            sent_ids.append(str(data.get("message_id")))
        if failures:
            logger.warning("yandex_messenger: часть картинок не ушла: %s", "; ".join(failures))
        return SendResult(
            success=True,
            message_id=sent_ids[-1],
            continuation_message_ids=tuple(sent_ids),
            error="; ".join(failures) or None,
            raw_response={"partial_failures": failures} if failures else None,
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        meta = self._chat_meta.get(chat_id) or {}
        return {
            "name": meta.get("name") or chat_id,
            "type": meta.get("type") or "group",
            "chat_id": chat_id,
        }


class YandexApiError(Exception):
    """API ответил ``ok: false`` или статусом, отличным от 200."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


# ── регистрация плагина ─────────────────────────────────────────────────────


def check_requirements() -> bool:
    """Пассивная проверка: токен задан в окружении профиля."""
    return bool(str(_get_scoped_secret("YANDEX_MESSENGER_TOKEN", "") or "").strip())


def validate_config(config: Any) -> bool:
    extra = getattr(config, "extra", None) or {}
    return bool(str(_extra_or_secret(extra, "token", "YANDEX_MESSENGER_TOKEN") or "").strip())


def is_connected(config: Any) -> bool:
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    """Env-only сборка: токен в .env должен включить платформу без config.yaml."""
    token = str(_get_scoped_secret("YANDEX_MESSENGER_TOKEN", "") or "").strip()
    if not token:
        return None
    return {
        "token": token,
        **_seed_extra_from_env(
            (
                ("YANDEX_MESSENGER_API_URL", "api_url", None),
                ("YANDEX_MESSENGER_POLL_INTERVAL", "poll_interval", float),
            ),
            home_env="YANDEX_MESSENGER_HOME_CHANNEL",
        ),
    }


async def _standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list] = None,
    force_document: bool = False,
) -> dict:
    """Отправка из процесса без шлюза (cron): свой короткоживущий клиент."""
    extra = getattr(pconfig, "extra", None) or {}
    token = str(_extra_or_secret(extra, "token", "YANDEX_MESSENGER_TOKEN") or "").strip()
    if not token:
        return {"error": "YANDEX_MESSENGER_TOKEN не задан"}
    api_url = str(_extra_or_secret(extra, "api_url", "YANDEX_MESSENGER_API_URL") or DEFAULT_API_URL).rstrip("/")

    adapter = YandexMessengerAdapter.__new__(YandexMessengerAdapter)  # без Base.__init__
    adapter.token = token
    adapter._registry_disabled = False
    adapter.api_url = api_url
    adapter._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT) if httpx else None
    if adapter._client is None:
        return {"error": "httpx не установлен"}
    try:
        last_id = None
        for chunk in _split_text(message):
            data = await adapter._api_post("/messages/sendText/", {
                **_send_target(chat_id), "text": chunk, "payload_id": uuid.uuid4().hex,
            })
            last_id = data.get("message_id")
        return {"success": True, "message_id": str(last_id)}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    finally:
        await adapter._close_client()


def register(ctx) -> None:
    """Точка входа плагина Hermes."""
    ctx.register_platform(
        name="yandex_messenger",
        label="Yandex Messenger",
        dashboard_description="Общение через Яндекс Мессенджер (Яндекс 360) по Bot API.",
        docs_url="https://yandex.ru/dev/messenger/doc/ru/",
        adapter_factory=YandexMessengerAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["YANDEX_MESSENGER_TOKEN"],
        install_hint="Нужен httpx (идёт с Hermes) и OAuth-токен бота из Яндекс 360",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="YANDEX_MESSENGER_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="YANDEX_MESSENGER_ALLOWED_USERS",
        allow_all_env="YANDEX_MESSENGER_ALLOW_ALL_USERS",
        allowlist_suppresses_pairing=True,
        max_message_length=MAX_TEXT_LENGTH,
        emoji="🟡",
        pii_safe=False,
        allow_update_command=True,
        platform_hint=(
            "Вы общаетесь в Яндекс Мессенджере. Поддерживается обычный текст; "
            "индикатора «печатает» нет, картинки и файлы приходят как пометка "
            "о вложении. Отвечайте коротко и по делу."
        ),
    )
