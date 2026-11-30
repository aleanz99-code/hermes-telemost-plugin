# Yandex Messenger — установка в другой инстанс Hermes

Плагин платформы: Hermes общается с чатами Телемоста (ранее — Яндекс Мессенджер,
Яндекс 360 для бизнеса)
через Bot API. Ядро Hermes не правится — всё лежит в одном каталоге плагина.

## Требования

- Git, Bash и Python 3.11+ на Linux, macOS или WSL.
- `hermes` в `PATH`, с поддержкой плагинов платформ. Тесты CI нацелены на Hermes v0.22.6.
- `httpx` — уже в зависимостях Hermes, ставить ничего не нужно.
- Бот в Яндекс 360 для бизнеса: **Телемост → Боты** → создать → получить
  OAuth-токен. У современных токенов встречается префикс `y0__`, но установщик
  не требует конкретного префикса. Добавьте бота в нужные чаты.
- Никакой внешний auth-service и портал не требуется: без
  `YANDEX_MESSENGER_AUTH_URL` доступ считается по allowlist из env.

## Установка

```bash
git clone https://github.com/aleanz99-code/hermes-yandex-messenger-.git hermes-yandex-messenger
cd hermes-yandex-messenger
./install.sh
```

Введите токен в скрытом приглашении. Установщик копирует плагин в
`$HERMES_HOME/plugins/yandex_messenger` и включает его командой Hermes.
По умолчанию `HERMES_HOME` — `~/.hermes`. Установщик включает плагин именно
в выбранном `HERMES_HOME`, даже если в `active_profile` сохранён другой профиль.
Для именованного профиля укажите абсолютный путь, например
`export HERMES_HOME="$HOME/.hermes/profiles/my-profile"`. В последующих командах
Hermes используйте тот же профиль; для корневого `HERMES_HOME` добавляйте
`--profile default` перед подкомандой, чтобы не переключиться на сохранённый профиль.

Для автоматизации передайте токен через stdin из доступного только владельцу
файла с правами `0600` или через менеджер секретов:

```bash
./install.sh --token-stdin < "$HOME/.config/telemost/bot-token"
```

В stdin должна быть ровно одна непустая строка токена, без кавычек и пробелов,
с необязательным завершающим LF. Не передавайте секрет аргументом команды,
не помещайте его в историю оболочки, репозиторий или логи CI. Для уже
настроенного или отдельно управляемого `.env` используйте `./install.sh --no-token`:
этот режим устанавливает и включает плагин, не меняя `.env`.

При записи токена установщик атомарно заменяет `.env` файлом с правами `0600`,
сохраняя другие настройки; символические ссылки вместо `.env` не поддерживаются.
При повторной установке прежний каталог сохраняется как
`$HERMES_HOME/yandex_messenger.bak-*`, вне `plugins/`, чтобы Hermes не обнаружил
его вместо новой версии. Старые каталоги `plugins/yandex_messenger.bak-*`
установщик переносит туда же, не перезаписывая уже существующие копии.
Не запускайте установщики параллельно и не редактируйте `.env` во время установки.
Если включение плагина не удалось, команда вернёт ошибку; файлы и токен не
откатываются. Устраните ошибку Hermes и повторите установку.

## Настройки (`$HERMES_HOME/.env`)

Нужно для доступа и cron:

```
YANDEX_MESSENGER_ALLOWED_USERS=<user-guid-1>,<user-guid-2>  # GUID пользователей
YANDEX_MESSENGER_HOME_CHANNEL=0/0/<uuid>              # чат для доставки cron-задач
```

Опционально:

```
YANDEX_MESSENGER_ALLOW_ALL_USERS=false       # для обычной работы оставьте allowlist включённым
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

В списке разрешённых пользователей указывайте только GUID (UUID) через запятую,
не логины и не адреса почты. Для поиска GUID по логину используйте метод Bot API
`GET /bot/v1/users/getUserLink`.
Не передавайте заголовок с токеном аргументом команды.

## Проверка

Для корневого `HERMES_HOME` используйте команды ниже. Если `HERMES_HOME`
указывает на именованный профиль, уберите `--profile default`.

```bash
hermes --profile default plugins validate "${HERMES_HOME:-$HOME/.hermes}/plugins/yandex_messenger"
hermes --profile default gateway restart
hermes --profile default gateway status
```

Установщик сам не перезапускает шлюз. Если шлюз не настроен как сервис,
используйте подкоманду `gateway run` для того же профиля. Напишите боту с
разрешённой учётной записи.

## Тесты

Из корня репозитория, без Hermes или токена:

```bash
bash -n install.sh
python3 -B tests/test_installer.py -v
```

Для тестов адаптера установите `pytest` и `pytest-asyncio` в окружении Hermes
и укажите путь к его исходникам. Тесты подменяют HTTP-клиент. Запускайте их с
временным профилем, без переменных рабочего окружения:

```bash
hermes_src="$HOME/.hermes/hermes-agent"
profile="$(mktemp -d)"
env -i PATH="$PATH" HOME="$profile" HERMES_HOME="$profile" PYTHONPATH="$hermes_src" \
    PYTHONDONTWRITEBYTECODE=1 "$hermes_src/venv/bin/python" -m pytest \
    -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function yandex_messenger/tests -q
```

Подготовку окружения CI см. в [ci.yml](.github/workflows/ci.yml).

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

- **0.5.0** — безопасность кнопок и групповых подтверждений, потоковые лимиты вложений,
  исправление отзыва доступа через реестр, безопасный установщик и CI.
- **0.4.4** — README приведён в соответствие с описанием репозитория: реакции, флаги, альбомы,
  пересланные вложения и настройки окружения.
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
