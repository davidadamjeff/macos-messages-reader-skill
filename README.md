# macOS iMessage (& SMS) Exporter

> A local, read-only skill and command-line tool for finding, exporting, and summarizing your macOS iMessages and SMS conversations.

Use it with Codex, Claude Code, or directly from the terminal. It reads Apple’s live Messages database without modifying it, so you can retrieve a focused conversation instead of creating a bulk archive first.

## Why this project

macOS Messages data is rich but awkward to query. This project turns it into a privacy-conscious, analysis-ready export while keeping database access local and read-only.

It is particularly useful when you want to:

- find recent messages with a person;
- export one date-bounded conversation for analysis;
- merge a person’s SMS, iMessage, phone, and email threads;
- include Apple voice-note transcriptions, replies, edits, reactions, and attachment context; or
- give a local coding agent a safe, focused Messages-reading capability.

## What it includes

- Read-only access to `~/Library/Messages/chat.db`, including live WAL-backed data.
- Contact resolution through macOS Contacts.
- Merged and GUID-deduplicated one-to-one histories.
- Text, compact JSON, and analysis-ready exports with response-time and activity statistics.
- Native voice-note transcription, tapbacks, replies, edit/unsend history, and rich-link context where Apple stores it.
- Optional local Apple Vision, PDF/DOCX/text extraction, and attachment copying.

> [!IMPORTANT]
> The scripts do not upload data and never write to `chat.db`. An AI provider only sees material that you explicitly pass into an AI conversation or that a local agent returns to one.

## Quick start

Just prompt Claude/Codex: install skill https://github.com/davidadamjeff/macos-imessage-sms-exporter

**Requirements:** macOS, Python 3.9+, and **Full Disk Access** for the terminal or local agent host. Install Xcode Command Line Tools only if you want optional Vision or document-text extraction.

```bash
git clone https://github.com/davidadamjeff/macos-imessage-sms-exporter.git
cd macos-imessage-sms-exporter
python3 messenger-reader/scripts/messages_query.py \
  --contact "+12025550100" \
  --limit 10 \
  --format text
```

Use a phone number or email address for the most precise first query. If macOS denies database access, grant Full Disk Access and retry. See [troubleshooting](docs/troubleshooting.md).

## Use it with an AI agent

### Codex

```bash
mkdir -p ~/.codex/skills
ln -s "$(pwd)/messenger-reader" ~/.codex/skills/messenger-reader
```

### Claude Code

```bash
mkdir -p ~/.claude/skills
ln -s "$(pwd)/messenger-reader" ~/.claude/skills/messenger-reader
```

Both integrations need to run locally on the Mac that has the Messages database. Cloud-only sessions cannot read your computer’s `chat.db`.

## Common tasks

### Read a recent, readable excerpt

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "+12025550100" \
  --limit 20 \
  --format text
```

### Find every matching one-to-one thread for a person

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "Alex" \
  --resolve-contacts \
  --list-chats
```

### Export a complete history for analysis

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "Alex" \
  --contact-name "Alex" \
  --me-name "Me" \
  --resolve-contacts \
  --include-all-matching-chats \
  --date-from 2026-01-01 \
  --limit 0 \
  --format compact \
  --output auto
```

Group chats are excluded by default. Add `--include-group-chats` only when you intend to include them.

## Privacy controls

Keep exports as narrow as possible: use one contact, a date range, and a limit when appropriate. Before an export leaves your machine, add `--redact-handles` to mask phone numbers and email addresses in handles and message text.

Never commit exports, copied attachments, personal configuration files, or Messages database files. Use the command-line tool directly when selected data must never enter an AI conversation.

## More capabilities

| Need | Option |
| --- | --- |
| Image labels, OCR, and face count | `--attachment-mode vision` |
| Copy attachments without touching originals | `--attachment-mode extract` |
| Both local Vision and attachment copies | `--attachment-mode both` |
| Omit response-time and activity statistics | `--no-stats` |
| Keep Apple message GUIDs for follow-up work | `--include-guids` |
| Configure repeated queries | `--config path/to/config.json` |

Copied attachments are written separately; original Messages attachments remain untouched. See the [skill instructions](messenger-reader/SKILL.md) for detailed agent behavior and the [troubleshooting guide](docs/troubleshooting.md) for permissions, missing attachments, and ambiguous contacts.

## Development

```bash
python3 -m unittest discover -s messenger-reader/tests -v
xcrun swiftc -typecheck messenger-reader/scripts/contacts_lookup.swift
xcrun swiftc -typecheck messenger-reader/scripts/vision_describe.swift
xcrun swiftc -typecheck messenger-reader/scripts/doc_text.swift
```

## License

[MIT](LICENSE)
