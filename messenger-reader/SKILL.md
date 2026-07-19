---
name: messenger-reader
description: Read, export, and summarize local macOS Messages/iMessage conversations from ~/Library/Messages/chat.db. Use for recent messages, complete chat history, voice-message transcriptions, attachments, local Apple Vision descriptions, attachment extraction, tapbacks/reactions, emoji preservation, or contact-based queries by name, phone, or email.
---

# Messenger Reader

## Core Workflow

Use this skill for local, read-only access to Apple's Messages database. Do not write to `chat.db`.

1. Use `scripts/messages_query.py` for normal requests.
2. Pass `--contact "<name, phone, email, or chat name>"` and `--limit N` for requests such as showing the latest messages with a contact.
3. Add `--resolve-contacts` when the user gives a name, phone, or email and the result should include every identifier stored for that person.
4. Set attachment handling with `--attachment-mode none|vision|extract|both`. `--describe-images` remains a backward-compatible shortcut for Vision.
5. For JSON exports, pass `--contact-name`, `--me-name`, and `--output auto` to create a readable `ME-CONTACT-start-date-end-date-json.txt` filename containing valid JSON.
6. Add `--resolve-contacts --include-all-matching-chats` when exporting a person across SMS, iMessage, phone, and email histories. Matching one-to-one chats are merged and deduplicated by message GUID; group chats are skipped unless `--include-group-chats` is explicitly passed.
7. Ignore chat metadata rows with zero joined messages before deciding whether a match is a private chat or a group chat. Empty legacy rows can contain several handles without representing an actual conversation.
8. Return concise message excerpts unless the user explicitly asks for raw JSON, a file export, or more context.

Example:

```bash
python3 scripts/messages_query.py --contact "Contact" --limit 10 --resolve-contacts --attachment-mode vision --format text
```

JSON export example:

```bash
python3 scripts/messages_query.py --contact "+1..." --contact-name "Contact" --me-name "Me" --date-from 2025-01-01 --resolve-contacts --include-all-matching-chats --attachment-mode both --format json --output auto
```

Config example:

```bash
python3 scripts/messages_query.py --config config.json --contact "+1..." --contact-name "Contact" --date-from 2025-01-01 --format json --output auto
```

Copy `config.example.json` to a private config path and choose one attachment mode:

- `none`: keep attachment metadata only.
- `vision`: add local Apple Vision labels, OCR, and face count for images.
- `extract`: copy all available attachments into a separate directory.
- `both`: run Vision for images and copy all available attachments.

Command-line arguments override config values. Never commit a personal config containing private paths or identifiers.

For ambiguous matches, list candidate chats first:

```bash
python3 scripts/messages_query.py --contact "Contact" --resolve-contacts --list-chats
```

## Output Handling

- Preserve privacy: only show the requested conversation window.
- Prefer chronological order for "last N messages" so the exchange reads naturally.
- Render tapbacks as compact emoji reactions: heart, thumbs up/down, haha, emphasis, or question.
- Normalize common text smileys such as `:)`, `;)`, `:D`, `<3`, and `:/` into emoji in the displayed excerpt.
- Preserve short text and emoji-only SMS from Apple's streamtyped attributed-body format. After an export, verify that message text never contains internal class names such as `NSMutableAttributedString` or `NSAttributedString`.
- Decode gzip-compressed attributed bodies before parsing plist or streamtyped content.
- For native voice messages, decode Apple's stored `IMAudioTranscription` from `attributedBody`. Use it as message text and preserve explicit transcription metadata; never invent a transcript when Apple did not store one.
- When extracting attachments, preserve the original files and write copies under `<attachments_dir>/<contact>/<message_id>/`.
- In JSON exports, include `schema_key`, `export`, and `participants` at the top of the payload so another reader can understand the file structure without extra notes.
- Use readable sender names in `sender` and `sender_name`; keep raw phone/email in `handle`.
- For each image attachment, include the file name plus a short Vision-derived description: likely labels, detected text, and face count when available.
- If Photos, Contacts, or Full Disk Access permissions block a request, explain the exact macOS permission needed and retry path.

## Scripts

- `scripts/messages_query.py`: read-only SQLite query tool for chats, messages, attachments, tapbacks, and optional Vision descriptions.
- `scripts/vision_describe.swift`: macOS Vision helper used by `--describe-images`.
- `scripts/contacts_lookup.swift`: optional Contacts helper used by `--resolve-contacts`.

Read `references/macos-messages.md` only when troubleshooting schema changes, permissions, or contact matching.
