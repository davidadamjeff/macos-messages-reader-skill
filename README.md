# macOS Messages Reader Skill

A local, read-only Codex skill for searching, exporting, and summarizing conversations from macOS Messages `chat.db`.

It supports SMS and iMessage, contact resolution, merged one-to-one histories, tapbacks, attachments, emoji-preserving rich-text decoding, JSON/text output, local Apple Vision analysis, and optional attachment extraction.

## Privacy

All database access and Apple Vision processing happen locally. The skill never writes to `chat.db` and does not upload messages or attachments.

Do not commit exports, copied attachments, contact files, personal config files, or any Messages database files. The included `.gitignore` blocks the common sensitive paths and formats.

## Requirements

- macOS
- Python 3.9 or later
- Full Disk Access for the terminal or Codex app reading `~/Library/Messages/chat.db`
- Contacts permission for name/phone/email resolution
- Xcode Command Line Tools for the optional Swift-based Apple Vision helper

## Install

```bash
git clone https://github.com/iDavid92/macos-messages-reader-skill.git
mkdir -p ~/.codex/skills
ln -s "$(pwd)/macos-messages-reader-skill/messenger-reader" ~/.codex/skills/messenger-reader
```

## Basic usage

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "+12025550100" \
  --contact-name "Contact" \
  --me-name "Me" \
  --limit 10 \
  --format text
```

Export a complete one-to-one history across matching SMS, iMessage, phone, and email chats:

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "Contact" \
  --contact-name "Contact" \
  --me-name "Me" \
  --resolve-contacts \
  --include-all-matching-chats \
  --limit 0 \
  --format json \
  --output auto
```

Group chats are excluded unless `--include-group-chats` is explicitly enabled.

## Attachment modes

Set `--attachment-mode` to one of:

- `none`: preserve attachment metadata only.
- `vision`: run local Apple Vision labels, OCR, and face counting on images.
- `extract`: copy available attachments to a separate directory.
- `both`: run Vision on images and copy all available attachments.

Example:

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "+12025550100" \
  --attachment-mode both \
  --attachments-dir ./exports/attachments \
  --format json \
  --output-dir ./exports \
  --output auto
```

Copied attachments are organized under `<attachments-dir>/<contact>/<message-id>/`. Original Messages attachments are left untouched.

## Configuration

Copy `messenger-reader/config.example.json` to a private location such as `config.json`, then run:

```bash
python3 messenger-reader/scripts/messages_query.py \
  --config config.json \
  --contact "+12025550100" \
  --contact-name "Contact" \
  --output auto
```

Command-line arguments override configuration values. Boolean config options can be disabled with matching `--no-*` arguments, for example `--no-include-group-chats`.

## Tests

```bash
python3 -m unittest discover -s messenger-reader/tests -v
xcrun swiftc -typecheck messenger-reader/scripts/contacts_lookup.swift
xcrun swiftc -typecheck messenger-reader/scripts/vision_describe.swift
```

## License

MIT
