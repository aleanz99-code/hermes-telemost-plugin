# Changelog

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
