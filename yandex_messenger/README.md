# Telemost (ex-Yandex Messenger) — плагин платформы для Hermes Agent

Подключение Hermes к чатам Телемоста (ранее — Яндекс Мессенджер, Яндекс 360 для
бизнеса) через Bot API.

> **Платформа:** 21.09.2026 Яндекс объединил Мессенджер и Телемост — чаты, треды,
> группы и звонки теперь в Телемосте, отдельные приложения Мессенджера больше не
> обновляются. Bot API переехал в раздел «Телемост» документации, хост остался прежним:
> `botapi.messenger.yandex.net` (проверено 29.11.2026; `botapi.telemost.yandex.net`
> не резолвится). Идентификаторы плагина (`yandex_messenger`, env `YANDEX_MESSENGER_*`)
> не менялись, чтобы не ломать существующие установки.
>
> Topics: `telemost`, `yandex-messenger`, `yandex-360`, `bot-api`, `hermes-agent-plugin`.

Плагин, ядро Hermes не правится: каталог целиком переносится в
`~/.hermes/plugins/yandex_messenger/`.

## Что делает

- **Входящие:** long polling `GET /bot/v1/messages/getUpdates` с `timeout=25`
  (сервер держит ответ до 25 с); `YANDEX_MESSENGER_LONG_POLL=false` возвращает
  обычный опрос с паузой `POLL_INTERVAL`.
- **Исходящие:** `POST /messages/sendText`, `/messages/sendImage`,
  `/messages/sendFile`; длинный текст режется на 5900 символов.
- **Авторизация:** `YANDEX_MESSENGER_ALLOWED_USERS` принимает только GUID (UUID)
  пользователей через запятую, не логины и не адреса почты. GUID можно найти по
  логину через `GET /bot/v1/users/getUserLink`. Для отладки есть
  `YANDEX_MESSENGER_ALLOW_ALL_USERS`.
- **Cron:** `deliver=yandex_messenger` работает и в отдельном процессе
  (`standalone_sender_fn`), домашний чат — `YANDEX_MESSENGER_HOME_CHANNEL`.

## Установка

Создайте бота в Яндекс 360 → **Телемост → Боты**. Используйте выданный там
OAuth-токен бота целиком (у современных токенов встречается префикс `y0__`;
ориентируйтесь на значение из интерфейса, а не на префикс).

Клонируйте репозиторий и запустите `./install.sh` из его корня. Ввод токена
скрыт; не передавайте токен аргументом. Затем настройте список разрешённых
пользователей, перезапустите шлюз и напишите боту. Команды установки, режим
`--token-stdin` и настройка профиля — в [INSTALL.md](../INSTALL.md).

## Особенности API, из-за которых код выглядит именно так

| Факт | Следствие в адаптере |
|---|---|
| `getUpdates` **удаляет** обновления с `update_id < offset` | offset хранится в `~/.hermes/yandex_messenger_offset.json` и пишется после каждого обновления; иначе рестарт шлюза теряет сообщения молча |
| Webhook и polling взаимоисключающи | адаптер только опрашивает; если у бота задан `webhook_url`, в лог уходит предупреждение — обновления не придут |
| Long polling есть: `timeout` до 25 с | `_fetch_updates` передаёт `timeout`, пауза между запросами не нужна; backoff остаётся на ошибках |
| Ровно один из `chat_id` / `user_id` / `login` | `send()` понимает `chat_id`, `user_id:<uuid>`, `login:<login>` и голый `login@домен` |
| Нет индикатора «печатает» | `send_typing()` — no-op |
| Редактирование — это `sendText` с `message_id` | `edit_message()`; `delete_message()` шлёт `/messages/delete/` |
| Кнопки: `suggest_buttons`, элемент — `{title, directives}` | `send_buttons()`; нажатие `server_action` приходит полем `bot_request` и разводится на approval/clarify; exec approvals — только в проверенном личном чате |
| У `sendImage` / `sendFile` нет подписи | подпись уходит отдельным текстовым сообщением |
| Лимит текста 6000 символов | режем на 5900, чтобы не упираться в край |
| Доставка webhook — at-least-once | дедупликация по `chat_id:message_id` (TTL 1 ч) |
| Ядро пускает произвольный `metadata` события **только от WhatsApp** (`gateway/session_envelope.py::_native_metadata`); для остальных платформ событие отбрасывается с `Native admission refused: invalid_params (metadata)` | адаптер ставит `metadata=None`; данные портала и так лежат в `raw_message` и `source` — читать их из `event.metadata` нельзя ни в адаптере, ни в хуках |

## Палитра команд

Голая `/commands` перехватывается адаптером и превращается в закреплённое
сообщение с кнопками (`suggest_buttons`, `layout=true`, `persist=true`):
Статус, Новая сессия, Модель, Сессии, Стоп, Все команды. Кнопки используют
директиву `send_message`, поэтому нажатие приходит обычным текстом команды и
обрабатывается штатным шлюзом. С аргументами (`/commands 2`) команда уходит
ядру как есть. Выключается `YANDEX_MESSENGER_COMMAND_PALETTE=false`,
закрепление — `YANDEX_MESSENGER_PALETTE_PIN=false`.

## Реакции, флаги, альбомы

- Реакции: `send_reaction(chat_id, message_id, name, remove=False)` ставит и снимает
  (`/messages/sendReaction/`, идемпотентно). Входящие события `reaction` разбираются и уходят
  в хук ядра (`reaction:added` / `reaction:removed`); чтобы они приходили, при подключении
  адаптер включает `get_reactions` через `/self/update/`
  (`YANDEX_MESSENGER_REACTIONS=false` отключает).
- Флаги сообщения — из `metadata`: `important`, `disable_notification`,
  `disable_web_page_preview`, `thread_id`, `reply_quote` (цитата работает только вместе с
  `reply_to`).
- Альбомы: `send_multiple_images()` собирает картинки (локальные файлы или URL) в `sendGallery`
  вместо N отдельных сообщений: до 10 картинок за запрос, каждая не больше 25 МБ, остальное —
  следующими альбомами. Частичный провал не скрывается: `raw_response["partial_failures"]`
  перечисляет, что не ушло.
- Настройка `get_reactions` выставляется на стороне бота при каждом подключении в обе стороны,
  поэтому `YANDEX_MESSENGER_REACTIONS=false` действительно выключает события реакций.

## Ограничения текущей версии

- Входящие вложения скачиваются: `images` (берётся полноразмерный вариант
  галереи), `file`; байты идут в `cache_media_bytes_async` → `media_urls` /
  `media_types` события, в текст — пометка `context_note()`. Лимит 25 МБ:
  больше — пометка в тексте, без скачивания. Стикеры не скачиваются (у них
  нет тела), остаётся пометка `[стикер]`.
- Approvals и clarify с выбором одного варианта используют `suggest_buttons`;
  clarify с несколькими вариантами остаётся текстовым.
- События изменения состава чата не обрабатываются.

## Тесты

См. [запуск тестов](../INSTALL.md#тесты). Тесты проверяют разбор обновлений,
дедупликацию, offset, отправку, права доступа, медиа и обработку ошибок API.
Сеть не используется: HTTP-клиент подменён заглушкой.

## Проверка плагина

```bash
hermes plugins validate ~/.hermes/plugins/yandex_messenger
```

Пересланные сообщения разбираются целиком: `forwarded_messages[].images` и
`forwarded_messages[].file` качаются тем же путём, что и обычные вложения (форма совпадает),
в пометке пишется «пересланное вложение». Проверено живым апдейтом 29.11.2026.

Для разбора недокументированных форм есть `YANDEX_MESSENGER_DUMP_UPDATES=<путь>`: каждый
сырой апдейт дописывается строкой JSON. По умолчанию выключено.
