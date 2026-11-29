# Changelog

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
