# hermes-yandex-messenger

Telemost (ex-Yandex Messenger) chats inside [Hermes Agent](https://github.com/NousResearch/hermes-agent)
— long polling, media, buttons, reactions. Platform plugin only; the core is not patched.

> Yandex merged Messenger into Telemost on 2026-09-21: chats, threads, groups and calls now live in
> Telemost, and the separate Messenger apps no longer receive updates. The Bot API moved to the
> "Telemost" docs section but keeps its host, `botapi.messenger.yandex.net` (checked 2026-11-29;
> `botapi.telemost.yandex.net` does not resolve). Plugin identifiers (`yandex_messenger`,
> `YANDEX_MESSENGER_*`) are unchanged so existing installs keep working.

Inbound by long-polling `getUpdates`; outbound via `sendText` / `sendImage` / `sendFile`. Dependencies: `httpx` (already shipped with Hermes). No SDK, no extra packages.

```
plugins/yandex_messenger/
├── adapter.py        # ~1580 lines: polling loop, auth gate, send/chunking/dedup
├── plugin.yaml       # manifest: requires_env / optional_env
├── __init__.py       # register()
└── tests/            # 63 offline tests, httpx client stubbed
```

## Why this exists

Hermes has no built-in Telemost (ex-Yandex Messenger) adapter, and the Bot API differs from Telegram in ways that break naive ports:

- `getUpdates` **deletes** every update below `offset` — the cursor has to live on disk, or a gateway restart silently eats queued messages.
- Long polling exists (`timeout` up to 25 s), unlike what the old docs claimed — the adapter uses it, with backoff only on errors.
- **Webhook and polling are mutually exclusive** — if the bot has `webhook_url` set, `getUpdates` returns nothing.
- Exactly one recipient per send: `chat_id` | `user_id` | `login`. An email in the update is a `login`, not a chat id.
- `sendImage` / `sendFile` carry **no caption** — the caption goes as a separate text message.
- Text limit is 6000 chars; messages are split at 5900 to leave room for engine prefixes.
- Core accepts a custom event `metadata` **only from WhatsApp** (`gateway/session_envelope.py::_native_metadata`); anything else is dropped with `Native admission refused: invalid_params (metadata)`. The adapter therefore sets `metadata=None` — see [CHANGELOG](CHANGELOG.md) 0.1.1.
- Inbound media needs `POST /messages/getFile/` with a **JSON** body — form-encoded returns `415 invalid_request`. Images arrive as galleries of one photo in several sizes; the original is the variant without `?size=` in its `file_id`.

## Buttons and editing

`send_buttons()` puts a `suggest_buttons` keyboard under a message; a press with a `server_action` directive comes back as a silent `bot_request` update (no message in the chat) and is routed to the approval/clarify resolvers. Approvals and `clarify` prompts therefore render as native buttons. Editing is `sendText` with `message_id`; deletion is `POST /messages/delete/`.

`/commands` (bare) is intercepted and rendered as a pinned keyboard (`layout=true`, `persist=true`) — buttons use the `send_message` directive, so a press arrives as the plain command text. `/commands <page>` still goes to the core.

There is **no** native "/" command menu in the Bot API (no `setMyCommands`); a command palette can only be emulated with buttons.

## Reactions, flags, albums

`send_reaction(chat_id, message_id, name, remove=False)` sets and clears a reaction
(`/messages/sendReaction/`, idempotent); inbound `reaction` events are routed to the core hook as
`reaction:added` / `reaction:removed`. `get_reactions` is switched on at connect via
`/self/update/` (`YANDEX_MESSENGER_REACTIONS=false` turns it off, including on the bot side).

Message flags come from event `metadata`: `important`, `disable_notification`,
`disable_web_page_preview`, `thread_id`, `reply_quote` (a quote needs a reply target).

`send_multiple_images()` bundles images into one `sendGallery` call — up to 10 per request, 25 MiB
each; a partial failure is reported in `raw_response["partial_failures"]`.

## Inbound media

Images and documents are downloaded and cached, then handed to the agent as files: `message_type` is `PHOTO` or `DOCUMENT`, paths land in `media_urls`, and the text carries a `[image 'photo.jpeg' saved at: …]` note. Limit — 25 MiB per attachment; above that the file is not fetched and the message keeps a note. Failed downloads also leave a note, never drop the message. Forwarded messages are unpacked: their `images` / `file` go through the same path and the note says "пересланное вложение". Stickers are text-only (`[стикер]`) — the API exposes no body for them.

## Install

```bash
unzip yandex_messenger_plugin.zip
cd yandex_messenger_plugin
./install.sh --token '<bot OAuth token>'
```

or manually:

```bash
cp -R yandex_messenger ~/.hermes/plugins/
hermes plugins enable yandex_messenger
hermes gateway restart
```

Requirements: Hermes Agent with the platform plugin API (`gateway.platforms.base.BasePlatformAdapter`, `gateway.platforms.helpers.MessageDeduplicator`), Python 3.11+. Last verified against Hermes v0.22.6.

## Configure

`~/.hermes/.env`:

```ini
YANDEX_MESSENGER_TOKEN=<bot OAuth token>          # required
YANDEX_MESSENGER_ALLOWED_USERS=<uuid>,<login>     # who may talk to the agent
YANDEX_MESSENGER_HOME_CHANNEL=0/0/<uuid>          # cron delivery target
# optional
YANDEX_MESSENGER_API_URL=https://botapi.messenger.yandex.net/bot/v1
YANDEX_MESSENGER_LONG_POLL=true                   # long polling, server holds up to timeout
YANDEX_MESSENGER_LONG_POLL_TIMEOUT=25
YANDEX_MESSENGER_POLL_INTERVAL=2                  # only when LONG_POLL=false
YANDEX_MESSENGER_AUDIO_AS_VOICE=true              # audio/* -> VOICE, enables STT
YANDEX_MESSENGER_COMMAND_PALETTE=true             # bare /commands -> pinned keyboard
YANDEX_MESSENGER_PALETTE_PIN=true
YANDEX_MESSENGER_REACTIONS=true                   # set/read reactions, enables get_reactions
YANDEX_MESSENGER_DUMP_UPDATES=                    # debug: JSONL of raw updates
YANDEX_MESSENGER_ALLOW_ALL_USERS=true             # debug only, disables the allowlist
```

Need a GUID for the allowlist:

```bash
curl -s -G -H "Authorization: OAuth $TOKEN" --data-urlencode "login=user@company.ru" \
  https://botapi.messenger.yandex.net/bot/v1/users/getUserLink
```

Optional portal integration (not needed for a standalone install): `YANDEX_MESSENGER_AUTH_URL`, `YANDEX_MESSENGER_BOT_SLUG`, `YANDEX_MESSENGER_AUTH_SERVICE_TOKEN` — lets an external auth service decide who is allowed and hand out the bot token. Leave empty and access falls back to the env allowlist.

## Verify

```bash
hermes plugins validate ~/.hermes/plugins/yandex_messenger
hermes gateway status          # expect a "Telemost (ex-Yandex Messenger)" line, active
curl -s -H "Authorization: OAuth $TOKEN" https://botapi.messenger.yandex.net/bot/v1/self/get
```

Tests (offline, no network):

```bash
cd ~/.hermes/hermes-agent
PYTHONPATH=$HOME/.hermes/hermes-agent venv/bin/python -m pytest \
  ~/.hermes/plugins/yandex_messenger/tests -q -o addopts=
# 63 passed
```

Note: if the ambient `.env` carries `BOT_SLUG` / `AUTH_URL`, the adapter talks to the real portal during tests — blank `adapter.bot_slug` in the test factory.

## Alternatives

Telemost / Yandex Messenger has Bot API clients, but nothing that plugs into an agent gateway.
Surveyed 2026-11-29 — note that projects written after the merge name the platform **Telemost**, while
older ones keep "yandex-messenger" in the name:

| Project | Language | What it is | Relation to this repo |
|---|---|---|---|
| [arielen/yandex-messenger-bot](https://pypi.org/project/yandex-messenger-bot/) | Python | Async framework: all 14 endpoints, routers, FSM, DI, pydantic v2, polling + webhook | Closest Python analogue, but a bot framework of its own — not a Hermes platform |
| [abugrin/yambot](https://pypi.org/project/yambot-client/) | Python | Lightweight async client (`yambot-client`, 0.2.1) | Transport-level client |
| [IvanKostin98/yandex-bot-client](https://pypi.org/project/yandex-bot-client/) | Python | aiogram-style minimal client (0.1.1) | Transport-level client |
| [rekurt/ymsdk](https://github.com/rekurt/ymsdk) | Go | Type-safe SDK, 28 methods, retry + `Retry-After`, idempotency keys | Go lane |
| [RentCeisy/yandex-messenger-bot-sdk](https://github.com/RentCeisy/yandex-messenger-bot-sdk) | PHP | Composer SDK for `sendMessage` & friends | PHP lane |
| [conarti/yandex-messenger-mcp](https://github.com/conarti/yandex-messenger-mcp) | TypeScript | MCP server exposing chats/history/threads as tools (cookie transport) | Different integration path: MCP tools, not a gateway platform |
| [jchibinin/telemost-claude-bot](https://github.com/jchibinin/telemost-claude-bot) | Python | Claude answering in Telemost (ex-Yandex Messenger) chats over the Bot API | Another LLM wired into the same chats, not a gateway platform |
| [mikhaylov-ya/telemost-mcp](https://github.com/mikhaylov-ya/telemost-mcp) | Python | Read-only MCP server for Telemost chats (cookie session) | MCP tools, not a gateway platform |
| [Bezooom/yandex-messenger-native](https://github.com/Bezooom/yandex-messenger-native) | Rust | Native Linux client for Messenger chats (Telemost backend) | Desktop client, different layer |
| Hermes plugin catalog | — | `alice-voice` (Yandex Alice input), dashboard probes | No Telemost / Yandex Messenger adapter in the catalog |

So: if you need **Hermes to answer in Telemost chats as a first-class platform** (sessions, tools, approvals, cron delivery), this repo is the only piece that does that today.

## License

MIT — see [LICENSE](LICENSE).
