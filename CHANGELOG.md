# Changelog

## Unreleased

- Add an offline regression test for the image URL branch: it drives the real send path with the real
  `tools.url_safety` validator (no module substitution), asserts the loader is never called, that the
  refusal reason is the safety check, and blocks DNS/TCP so the test cannot reach the network.
- CI adapter job is a matrix now: the pinned v0.22.6 commit stays and current `main` is added, with the
  whole adapter suite running on both (`tools.url_safety` is a generated shim to `utils.url_safety` on
  `main`).

## 0.5.1 — 2026-11-30

- Fix first access-denial notification and chat-title lookup on hosts whose monotonic uptime is below one hour / ten minutes. A zero timestamp is now treated as an unset sentinel, not a previous event.
- Add low-uptime regression tests for both paths (GitHub Actions runner initially failed four tests).

## 0.5.0 — 2026-11-30

- Bind approval/clarification buttons to one-time server-issued actions; decline group exec approvals without text fallback and reject shared-chat typed approval commands.
- Prioritize explicit portal denials, stop polling when the registry disables or removes a bot, and cap inbound downloads by streaming and attachment count.
- Protect image URL fetches from SSRF, sanitize upstream API errors and webhook logs, and limit raw update dump permissions.
- Rework installer: token only by hidden prompt or stdin, atomic 0600 `.env` update, backups outside plugin discovery, explicit profile enablement and regression tests.
- Add isolated CI for adapter and installer, update portable installation docs and GUID-only allowlist guidance.

## 0.4.4 — 2026-11-29

- README rewritten to match the new repository description: platform named first (Telemost, ex-Yandex
  Messenger), features listed as long polling / media / buttons / reactions.
- Documented everything shipped since 0.2.0 that the README still missed: reactions and the hook,
  message flags, albums with their limits, forwarded attachments.
- Env block in the README is complete (long polling, voice, palette, reactions, update dump).
- Fixed stale numbers: text is split at 5900 (was 4000), 63 tests (was 23).

## 0.4.3 — 2026-11-29

- **Platform renamed**: on 2026-09-21 Yandex merged Messenger into Telemost — chats, threads,
  groups and calls now live in Telemost and the standalone Messenger apps are no longer updated.
  Labels, titles and docs now read "Telemost (ex-Yandex Messenger)"; the Bot API host
  (`botapi.messenger.yandex.net`) and all plugin identifiers (`yandex_messenger`,
  `YANDEX_MESSENGER_*`) are unchanged, so existing installs keep working.
- README alternatives survey refreshed: projects created after the merge name the platform
  Telemost (`telemost-claude-bot`, `telemost-mcp`, `yandex-messenger-native`).
- File/test counts in the README updated; README no longer claims 23 tests.

## 0.4.2 — 2026-11-29

- Documentation and metadata neutralised for public release: no references to internal
  infrastructure or product names, license holder simplified, test fixture email moved to
  `example.org`.
- INSTALL: the polling section no longer claims long polling is unsupported, and the restart
  note no longer prescribes one specific supervisor.

## 0.4.1 — 2026-11-29

Review fixes for 0.4.0:

- Reaction settings are applied only after the token is resolved and `self/get` succeeded — in
  registry-managed installs (`bot_slug` without an env token) the old order sent an empty
  `Authorization` header and 401'd on every connect.
- `get_reactions` is now written in both directions, so `YANDEX_MESSENGER_REACTIONS=false`
  actually turns the events off instead of leaving the bot-side flag on.
- `send_reaction()` converts ids inside the try block — a non-numeric `message_id` returns `False`
  instead of raising `ValueError`.
- Inbound reactions from senders that fail the same access check as messages are dropped.
- Albums: 10 images per `sendGallery` request, 25 MB per image, and a partial failure is reported
  through `raw_response["partial_failures"]` instead of a bare success.
- `thread_id` from metadata is validated (warning + skip instead of a failed send); a dropped
  `reply_quote` is logged at debug.
- 63 tests (was 55).

## 0.4.0 — 2026-11-29

- **Reactions**: `send_reaction()` (set/remove, idempotent) and inbound `reaction` events routed to
  the core hook (`reaction:added` / `reaction:removed`); `get_reactions` is switched on at connect
  via `/self/update/` (disable with `YANDEX_MESSENGER_REACTIONS=false`).
- **Message flags** from `metadata`: `important`, `disable_notification`,
  `disable_web_page_preview`, `thread_id`, `reply_quote` (quote only with a reply target).
- **Albums**: `send_multiple_images()` bundles local files or URLs into one `sendGallery` call.
- Text limit raised 4000 → 5900 (API allows 6000).
- 55 tests (was 50).

## 0.3.3 — 2026-11-29

- Connect log reports the actual intake mode (`long polling, timeout 25 s` vs `опрос каждые N с`)
  instead of always claiming a 2 s interval.

## 0.3.2 — 2026-11-29

- **Forwarded attachments**: `forwarded_messages[].images` / `.file` are now downloaded like any
  other attachment (same payload shape — confirmed by capturing a real forwarded photo:
  `images` inside the forwarded element with `?size=` variants). Notes read
  "пересланное вложение: …". Previously only the forwarded text reached the agent.
- `YANDEX_MESSENGER_DUMP_UPDATES=<path>`: opt-in JSONL dump of raw updates, for shapes the docs
  do not describe.
- 50 tests (was 47).

## 0.3.1 — 2026-11-29

Fixes from the self-review:

- **Security**: a button press (`bot_request`) is now authorized before it can resolve an
  approval or a clarify — the same check as for messages (portal / allowlist, fail-closed).
  Previously any member of a group chat could press "Approve" for the owner.
- Empty text with a keyboard no longer sends `text=""` (the API answers 400
  `[text: size must be between 1 and 6000]`); a placeholder is used.
- `send_buttons()` reports `continuation_message_ids`, so long texts split into chunks stay
  editable/deletable as a whole.
- Attachments download in parallel (max 3), preserving order — a 10-photo gallery is no longer
  10 sequential round-trips.
- `/chats/get/` in the inbound path is bounded to 3 s (was 10 s) — a slow chat list no longer
  delays the first message from a new chat.
- `sendText` payloads are built in one helper (`_text_payload`) instead of three copies.
- Boolean env options warn once on an unrecognised value instead of silently turning false.
- Palette gained a "Текстом" button (`/commands 1`) — the full text list stays reachable.
- 47 tests (was 42).

## 0.3.0 — 2026-11-29

- **Long polling** (`timeout[1..25]`, default 25): instant delivery instead of a 2 s polling
  interval; `YANDEX_MESSENGER_LONG_POLL=false` restores the old busy-poll. The client timeout is
  raised above the server hold so a long poll is not cut off.
- **Voice messages**: `audio/*` attachments become `MessageType.VOICE` (STT now runs);
  `YANDEX_MESSENGER_AUDIO_AS_VOICE=false` keeps them as plain audio files.
- **Chat titles**: names/types come from `GET /chats/get/` (10 min cache) instead of the raw
  `chat_id`, so sessions get readable titles.
- **Edit/delete**: `edit_message()` (sendText with `message_id`) and `delete_message()`
  (`/messages/delete/`).
- **Buttons**: `send_buttons()`, approval prompts and single-choice `clarify` render native
  `suggest_buttons`; presses arrive as `bot_request` (`server_action`) and resolve through
  `tools.approval` / `tools.clarify_gateway`. Multi-select clarify keeps the text fallback.
- **Command palette**: bare `/commands` becomes a pinned keyboard (Статус / Новая сессия /
  Модель / Сессии / Стоп / Все команды); presses send the command text as the user, so the core
  gateway handles them. `/commands <page>` passes through. Disable with
  `YANDEX_MESSENGER_COMMAND_PALETTE=false` / `YANDEX_MESSENGER_PALETTE_PIN=false`.
- 42 tests (was 30).

## 0.2.0 — 2026-11-29

- **Inbound attachments.** Images (`images` galleries — the full-size variant is chosen over
  previews) and documents (`file`) are downloaded via `POST /messages/getFile/` and cached with
  `cache_media_bytes_async`, then attached to the event as `media_urls` / `media_types`
  (`media_text_inlined=[False]`). `message_type` becomes `PHOTO` or `DOCUMENT`, and the text
  carries `CachedMedia.context_note()` so the agent can find the file.
- Attachments larger than 25 MiB are not downloaded; a failed download leaves a note in the text
  instead of dropping the message. Stickers stay a `[стикер]` note — the API has no body for them.
- 7 new tests (30 total) cover variant picking, document handling, successful download,
  failure note and the size cap.

## 0.1.1 — 2026-11-29

- **Fix:** dropped the custom `metadata` dict from `MessageEvent`. Core admits adapter metadata
  only for WhatsApp (`gateway/session_envelope.py::_native_metadata`), so on current Hermes every
  inbound Yandex message was discarded with `Native admission refused: invalid_params (metadata)`
  before reaching the agent. Portal data is still available in `raw_message` and `source`.
- Test `test_portal_user_allows_authorized_and_marks_source` now asserts `event.metadata is None`;
  authorization is still covered through `source.role_authorized`.
- Docs: the metadata contract is documented in README/INSTALL.

## 0.1.0

- First release: polling adapter, allowlist + optional external auth gate, sendText/sendImage/sendFile,
  offset persistence, dedup by `chat_id:message_id`, cron delivery, 23 offline tests.
