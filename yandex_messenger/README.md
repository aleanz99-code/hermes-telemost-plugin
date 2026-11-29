# Yandex Messenger — плагин платформы для Hermes Agent

Подключение Hermes к Яндекс Мессенджеру (Яндекс 360 для бизнеса) через Bot API.
Плагин, ядро Hermes не правится: каталог целиком переносится в
`~/.hermes/plugins/yandex_messenger/`.

## Что делает

- **Входящие:** длинный опрос `GET /bot/v1/messages/getUpdates` (параметр
  `timeout` у Яндекса отсутствует, поэтому пауза между запросами 2 с).
- **Исходящие:** `POST /messages/sendText`, `/messages/sendImage`,
  `/messages/sendFile`; длинный текст режется на 4000 символов.
- **Авторизация:** штатные `YANDEX_MESSENGER_ALLOWED_USERS` (UUID или логин
  через запятую) и `YANDEX_MESSENGER_ALLOW_ALL_USERS`.
- **Cron:** `deliver=yandex_messenger` работает и в отдельном процессе
  (`standalone_sender_fn`), домашний чат — `YANDEX_MESSENGER_HOME_CHANNEL`.

## Установка

1. Создать бота: Яндекс 360 для бизнеса → Мессенджер → **Боты** → создать,
   там же выдаётся OAuth-токен (`At...`). Бота добавить в нужные чаты
   (в личке с ботом он тоже работает).
2. Положить токен в `~/.hermes/.env`:
   ```
   YANDEX_MESSENGER_TOKEN=At...
   YANDEX_MESSENGER_ALLOWED_USERS=<uuid-или-логин>,...
   YANDEX_MESSENGER_HOME_CHANNEL=0/0/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
   ```
3. Включить плагин и перезапустить шлюз:
   ```
   hermes plugins enable yandex_messenger
   hermes gateway restart
   ```
4. Проверить: `hermes gateway status` (строка Yandex Messenger) и написать боту.

## Особенности API, из-за которых код выглядит именно так

| Факт | Следствие в адаптере |
|---|---|
| `getUpdates` **удаляет** обновления с `update_id < offset` | offset хранится в `~/.hermes/yandex_messenger_offset.json` и пишется после каждого обновления; иначе рестарт шлюза теряет сообщения молча |
| Webhook и polling взаимоисключающи | адаптер только опрашивает; если у бота задан `webhook_url`, в лог уходит предупреждение — обновления не придут |
| Нет параметра `timeout` (не long-poll) | фиксированная пауза `YANDEX_MESSENGER_POLL_INTERVAL`, по умолчанию 2 с, с экспоненциальным backoff при ошибках |
| Ровно один из `chat_id` / `user_id` / `login` | `send()` понимает `chat_id`, `user_id:<uuid>`, `login:<login>` и голый `login@домен` |
| Нет индикатора «печатает» | `send_typing()` — no-op |
| У `sendImage` / `sendFile` нет подписи | подпись уходит отдельным текстовым сообщением |
| Лимит текста 6000 символов | режем на 4000, чтобы не упираться в край |
| Доставка webhook — at-least-once | дедупликация по `chat_id:message_id` (TTL 1 ч) |
| Ядро пускает произвольный `metadata` события **только от WhatsApp** (`gateway/session_envelope.py::_native_metadata`); для остальных платформ событие отбрасывается с `Native admission refused: invalid_params (metadata)` | адаптер ставит `metadata=None`; данные портала и так лежат в `raw_message` и `source` — читать их из `event.metadata` нельзя ни в адаптере, ни в хуках |

## Ограничения текущей версии

- Входящие вложения скачиваются: `images` (берётся полноразмерный вариант
  галереи), `file`; байты идут в `cache_media_bytes_async` → `media_urls` /
  `media_types` события, в текст — пометка `context_note()`. Лимит 25 МБ:
  больше — пометка в тексте, без скачивания. Стикеры не скачиваются (у них
  нет тела), остаётся пометка `[стикер]`.
- Кнопки (`suggest_buttons` / `action_buttons`) не используются — approvals и
  clarify приходят обычным текстом.
- Реакции и события состава чата (`get_reactions`, `get_members_changed`)
  игнорируются.

## Тесты

```bash
cd ~/.hermes/hermes-agent
PYTHONPATH=$HOME/.hermes/hermes-agent venv/bin/python -m pytest \
    ~/.hermes/plugins/yandex_messenger/tests -q -o addopts=
```

18 проверок: разбор обновлений, дубли, offset между рестартами, chunking,
адресация `chat_id/user_id/login`, ошибки API, отсутствие токена.
Сеть не используется — httpx-клиент подменён заглушкой.

## Проверка плагина

```bash
hermes plugins validate ~/.hermes/plugins/yandex_messenger
```
