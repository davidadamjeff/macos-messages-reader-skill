---
name: messenger-reader
description: Read, summarize, and export local macOS Messages/iMessage conversations from ~/Library/Messages/chat.db for AI analysis. Use when the user asks for recent messages, chat history, a conversation export, relationship or communication analysis, voice-message transcriptions, attachments, image descriptions, tapbacks/reactions, edited or unsent messages, response times, or contact-based queries from the local Messages database.
---

# Messenger Reader

## Core Workflow

Use this skill for local, read-only access to Apple's Messages database. Do not write to `chat.db`.

1. Use `scripts/messages_query.py` for every request.
2. For a readable excerpt, pass `--contact "<name, phone, email, or chat name>" --limit N --format text`.
3. For anything the AI will analyze, use the default `compact` format and write a file. Compact is a superset of the old verbose JSON: nothing is lost, and it is roughly 4x smaller.
4. Add `--resolve-contacts` when the user gives a name, phone, or email and the result should cover every identifier stored for that person.
5. Add `--resolve-contacts --include-all-matching-chats` when exporting a person across SMS, iMessage, phone, and email histories. Matching one-to-one chats are merged and deduplicated by message GUID; group chats are skipped unless `--include-group-chats` is passed.
6. Set attachment handling with `--attachment-mode none|vision|extract|both`. `--describe-images` remains a shortcut for Vision.
7. Ignore chat metadata rows with zero joined messages before deciding whether a match is a private chat or a group chat. Empty legacy rows can list several handles without representing a real conversation.
8. Return concise excerpts unless the user explicitly asks for raw JSON, a file export, or more context.

Readable excerpt:

```bash
python3 scripts/messages_query.py --contact "Contact" --limit 10 --resolve-contacts --format text
```

Full export for analysis:

```bash
python3 scripts/messages_query.py --contact "+1..." --contact-name "Contact" --me-name "Me" --date-from 2025-01-01 --resolve-contacts --include-all-matching-chats --describe-images --output auto
```

With a config file:

```bash
python3 scripts/messages_query.py --config config.json --contact "+1..." --contact-name "Contact" --date-from 2025-01-01 --output auto
```

Copy `config.example.json` to a private config path. Command-line arguments override config values. Never commit a personal config containing private paths or identifiers.

For ambiguous matches, list candidate chats first:

```bash
python3 scripts/messages_query.py --contact "Contact" --resolve-contacts --list-chats
```

## Limits and Date Ranges

`--date-from`/`--date-to` without `--limit` export the **whole range**. `--limit N` always wins when given, and `--limit 0` means no limit. A bare `--date-to 2026-05-27` covers that entire day including its final second.

## Export Shape

The compact export is JSON even though the recommended filename ends in `-json.txt`. It carries its own `readme` and `fields` legend, so a reader needs no external notes.

- Empty fields are **omitted**, not written as null. A plain message is just `id`, `t`, `s`, `text`.
- Tapbacks are folded into `reactions` on the message they target; they are not separate timeline entries. Reactions whose target falls outside the exported window are listed under `orphan_reactions` so nothing disappears silently.
- `reply_to` links an inline reply to the message it answers.
- `reply_after_s` is on turn changes only; `read_after_s` is present where Messages recorded a read receipt.
- `unsent` marks retracted messages; `edited` carries earlier versions when Apple kept them.
- `effect` (send effects), `app` and `link` (link previews and app balloons) are included when present.
- `stats` and `sessions` are precomputed: volume per person, word and length asymmetry, reply and read latency, conversation sessions with who opened and closed them, silences, and activity by month, weekday, and hour. Do not recompute what is already there.
- `--no-stats` drops both derived blocks; `--include-guids` keeps Apple GUIDs; `--session-gap-hours` and `--silence-days` tune the derived layer.

## Output Handling

- Preserve privacy: only show the requested conversation window. Offer `--redact-handles` when an export leaves the machine; it masks phone numbers and email addresses in handles and in message text.
- Prefer chronological order for "last N messages" so the exchange reads naturally.
- Normalize common text smileys such as `:)`, `;)`, `:D`, `<3`, and `:/` into emoji in the displayed excerpt.
- Preserve short text and emoji-only SMS from Apple's streamtyped attributed-body format. After an export, verify that message text never contains internal class names such as `NSMutableAttributedString`.
- Decode gzip-compressed attributed bodies before parsing plist or streamtyped content.
- For native voice messages, decode Apple's stored `IMAudioTranscription` from `attributedBody`. Use it as message text and never invent a transcript when Apple did not store one; `transcript: null` is the honest signal.
- When extracting attachments, preserve the originals and write copies under `<attachments_dir>/<contact>/<message_id>/`. Exports reference them by a path relative to the export file.
- Image attachments get Apple Vision labels, OCR, and face count. PDF, DOCX, and text attachments get their text extracted (`--doc-text-chars`, 0 disables).
- Vision is slow: budget several seconds per full-size photo, so a large export with `--describe-images` runs for minutes. Check `stats.attachment_coverage` afterwards. A high `file_missing` count means those attachments are iCloud-offloaded and unreadable on this Mac, which is normal; a high `vision_failed` count is a real problem worth reporting.
- If Photos, Contacts, or Full Disk Access permissions block a request, explain the exact macOS permission needed and the retry path.

## Scripts

- `scripts/messages_query.py`: read-only SQLite query tool for chats, messages, attachments, reactions, threading, edits, and derived statistics.
- `scripts/vision_describe.swift`: macOS Vision helper. Batched — pass `--stdin` with one path per line. The caller sends files in chunks, which keeps the process-startup saving without letting one slow file time out the whole run.
- `scripts/doc_text.swift`: PDFKit helper that extracts text from PDF attachments. Same batched `--stdin` interface.
- `scripts/contacts_lookup.swift`: optional Contacts helper used by `--resolve-contacts`.

Run the tests with `python3 -m unittest discover -s tests`.

Read `references/macos-messages.md` only when troubleshooting schema changes, permissions, or contact matching.
