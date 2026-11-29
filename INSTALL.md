# Yandex Messenger — установка в другой инстанс Hermes

Плагин платформы: Hermes общается с чатами Телемоста (ранее — Яндекс Мессенджер,
Яндекс 360 для бизнеса)
через Bot API. Ядро Hermes не правится — всё лежит в одном каталоге плагина.

## Состав архива

- `yandex_messenger/` — плагин (adapter.py, `__init__.py`, `plugin.yaml`, README, тесты)
- `install.sh` — копирование в `~/.hermes/plugins/`, запись токена, включение плагина
- `INSTALL.md` — этот файл

## Требования

- Hermes Agent с plugin-API платформ (`gateway.platforms.base.BasePlatformAdapter`,
  `gateway.platforms.helpers.MessageDeduplicator`). Проверено на текущем инстансе
  Python 3.11.
- `httpx` — уже в зависимостях Hermes, ставить ничего не нужно.
- Бот в Яндекс 360 для бизнеса: **Телемост → Боты** → создать → получить
  OAuth-токен. Бота добавить в чаты, где он должен отвечать.
- Никакой внешний auth-service и портал не требуется: без
  `YANDEX_MESSENGER_AUTH_URL` доступ считается по allowlist из env.

## Установка

```bash
unzip yandex_messenger_plugin.zip
cd yandex_messenger_plugin
./install.sh --token '<OAuth-токен бота>'
```

Или вручную:

```bash
cp -R yandex_messenger ~/.hermes/plugins/
hermes plugins enable yandex_messenger
hermes gateway restart
```

## Настройки (`~/.hermes/.env`)

Обязательно:

```
YANDEX_MESSENGER_TOKEN=<токен бота>
```

Нужно для доступа и cron:

```
YANDEX_MESSENGER_ALLOWED_USERS=<uuid>,<login@домен>   # иначе пускать некого
YANDEX_MESSENGER_HOME_CHANNEL=0/0/<uuid>              # чат для доставки cron-задач
```

Опционально:

```
YANDEX_MESSENGER_ALLOW_ALL_USERS=true        # отладка, отключает allowlist
YANDEX_MESSENGER_API_URL=https://botapi.messenger.yandex.net/bot/v1
YANDEX_MESSENGER_POLL_INTERVAL=2              # только при LONG_POLL=false
YANDEX_MESSENGER_LONG_POLL=true               # timeout=25, сервер сам ждёт
YANDEX_MESSENGER_LONG_POLL_TIMEOUT=25
YANDEX_MESSENGER_AUDIO_AS_VOICE=true          # audio/* → VOICE, включает STT
YANDEX_MESSENGER_COMMAND_PALETTE=true         # голая /commands → кнопки
YANDEX_MESSENGER_PALETTE_PIN=true             # закреплять палитру
YANDEX_MESSENGER_AUTH_URL=                    # внешний портал: доступ по учётке
YANDEX_MESSENGER_BOT_SLUG=                    # внешний портал: токен из реестра ботов
YANDEX_MESSENGER_AUTH_SERVICE_TOKEN=
```

Три последние строки нужны только при подключении внешнего портала (реестр ботов и auth-service).
В чужом инстансе их не заполнять: адаптер пойдёт по env-токену и allowlist.

Где взять UUID для allowlist: `curl -s -G -H "Authorization: OAuth $TOKEN"
--data-urlencode "login=user@company.ru"
https://botapi.messenger.yandex.net/bot/v1/users/getUserLink`.

## Проверка

```bash
hermes plugins validate ~/.hermes/plugins/yandex_messenger
hermes gateway status            # строка Yandex Messenger, state active
# токен жив и webhook не мешает:
curl -s -H "Authorization: OAuth $TOKEN" https://botapi.messenger.yandex.net/bot/v1/self/get
```

Тесты плагина (без сети, httpx подменён заглушкой):

```bash
cd ~/.hermes/hermes-agent
PYTHONPATH=$HOME/.hermes/hermes-agent venv/bin/python -m pytest \
    ~/.hermes/plugins/yandex_messenger/tests -q -o addopts=
```

Ожидаемо: 23 passed. В боевом `.env` этого инстанса быть не должно
`BOT_SLUG`/`AUTH_URL` — иначе тесты пойдут в настоящий реестр (питфол из скилла).

## Грабли, из-за которых код именно такой

- `getUpdates` удаляет всё с `update_id < offset`. Offset хранится в
  `~/.hermes/yandex_messenger_offset.json` профиля; при потере файла шлюз
  молча пропустит накопленные сообщения.
- Webhook и polling несовместимы: если у бота задан `webhook_url`, `getUpdates`
  ничего не отдаёт — в логе будет предупреждение.
- Приём: long polling (`getUpdates` с `timeout`, по умолчанию 25 с); фиксированный
  интервал (`POLL_INTERVAL`) и backoff остаются как запасной режим.
- Один адресат на отправку: `chat_id` | `user_id` | `login`.
- Токен подхватывается только при старте шлюза — правка `.env` требует
  `hermes gateway restart` (под systemd — `systemctl --user reload hermes-gateway`,
  применяется в конце текущего хода).
- Два живых инстанса с одним токеном воруют друг у друга `getUpdates`:
  один бот — один шлюз.
- **`metadata` события ядро принимает только от WhatsApp** (`gateway/session_envelope.py::_native_metadata`).
  Адаптер ставит `metadata=None`; если вернуть туда свой словарь, на новых версиях Hermes
  каждое сообщение отбрасывается с `Native admission refused: invalid_params (metadata)`
  ещё до обработки — и в чат ничего не приходит.

## История версий

- **0.4.4** — README приведён в соответствие с описанием репозитория: реакции, флаги, альбомы,
  пересланные вложения, полный список env; поправлены устаревшие цифры (5900 символов, 63 теста).
- **0.4.3** — платформа переименована: Мессенджер объединён с Телемостом (21.09.2026),
  в подписях и документации — «Телемост (ранее Яндекс Мессенджер)»; хост Bot API и
  идентификаторы плагина не менялись.
- **0.4.2** — нейтральные формулировки для публикации: убраны упоминания внутреннего контура,
  поправлен раздел про long polling и заметка о перезапуске шлюза.
- **0.4.1** — фиксы ревью 0.4.0: порядок включения реакций (после токена), честное выключение
  `get_reactions`, `send_reaction` без `ValueError`, доступ для входящих реакций, лимиты и
  частичный результат альбомов.
- **0.4.0** — реакции в обе стороны (`send_reaction`, события `reaction`,
  авто-включение `get_reactions`), флаги сообщений (`important`, тишина, превью, тред, цитата),
  альбомы `sendGallery`, лимит текста 5900.
- **0.3.2** — пересланные вложения (`forwarded_messages[].images/.file`) скачиваются как обычные;
  опциональный дамп сырых апдейтов `YANDEX_MESSENGER_DUMP_UPDATES`.
- **0.3.1** — фиксы по ревью: проверка доступа при нажатии кнопки (чужой не подтвердит
  approval), плейсхолдер вместо пустого текста с клавиатурой, continuation-ids при нарезке,
  параллельное скачивание вложений (до 3), таймаут `/chats/get/` 3 с, единый сборщик payload,
  предупреждение при неверном boolean, кнопка «Текстом» в палитре.
- **0.3.0** — long polling (`timeout=25`), голосовые как `VOICE` (STT), имена чатов из
  `/chats/get/`, правка (`edit_message`) и удаление (`delete_message`), кнопки
  `suggest_buttons` для approvals и clarify (нажатие — `bot_request`); голая `/commands` —
  закреплённая палитра кнопками (Статус, Новая сессия, Модель, Сессии, Стоп, Все команды).
- **0.2.0** — входящие вложения: картинки (`images`, полноразмерный вариант) и файлы (`file`)
  качаются через `POST /messages/getFile/` с **JSON**-телом и складываются в `media_urls`
  события; в текст идёт пометка с путём. Лимит 25 МБ, отказы не теряются — остаётся пометка.
- **0.1.1** — убрана передача `metadata` в `MessageEvent` (ломала приём сообщений на ядре
  с закрытым контрактом метаданных). Тест `test_portal_user_allows_authorized_and_marks_source`
  проверяет `event.metadata is None`; авторизация — через `source.role_authorized`.
- **0.1.0** — первая версия.
