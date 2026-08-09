# macOS Messages Reader Agent Skill

A local, read-only Agent Skill for searching, exporting, and summarizing conversations from macOS Messages `chat.db`. It works with Codex, Claude Code, and directly from the command line.

It supports SMS and iMessage, contact resolution, merged one-to-one histories, Apple voice-message transcriptions, folded tapbacks, replies, edits and unsent messages, attachments, emoji-preserving rich-text decoding, compact JSON/text output, local Apple Vision analysis, document-text extraction, and optional attachment extraction.

## Start here

This is the shortest path to a successful, read-only query:

```bash
git clone https://github.com/davidadamjeff/macos-messages-reader-skill.git
cd macos-messages-reader-skill
python3 messenger-reader/scripts/messages_query.py \
  --contact "+12025550100" \
  --limit 10 \
  --format text
```

If macOS refuses access to the database, give the terminal or local agent app
**Full Disk Access**, then run the same command again. See
[troubleshooting](docs/troubleshooting.md) for permission errors, empty results,
and attachment issues.

## How this differs from other exporters

This project is an agent-first, selective reader rather than a bulk archive pipeline. It is designed for requests such as "show my latest messages with Alex," date-bounded conversation exports, and AI-assisted summaries while keeping database access read-only.

Compared with [VasimPatel/imessage-exporter](https://github.com/VasimPatel/imessage-exporter), this project focuses on:

- direct integration with Codex and Claude Code through the Agent Skills format
- read-only queries against the live Messages database, including current WAL-backed data
- native macOS Contacts resolution and merging phone/email histories for one person
- message GUID deduplication and default exclusion of group conversations
- decoding attributed message bodies while preserving short text and emoji
- decoding Apple's stored transcriptions for native Messages voice notes
- compact, self-describing exports with conversation sessions and derived response-time/activity statistics
- folded tapbacks, inline reply links, edit/unsend history, attachment metadata, optional extraction, and local Apple Vision analysis
- local text extraction from PDF, DOCX, and plain-text attachments

`imessage-exporter` is a better fit when you want a conventional bulk archive organized by contact and date, CSV output, scheduled database snapshots and backups, or Qdrant preparation. The projects are complementary: use this one for conversational retrieval and agent workflows, and a bulk exporter for long-running archival pipelines.

## Privacy

The bundled scripts read the database and run Apple Vision locally. They never write to `chat.db` or upload messages or attachments themselves.

When an AI agent summarizes script output, selected message content may be processed by that agent's model provider according to its settings and privacy policy. Use the command-line interface directly when output must remain entirely outside an AI conversation.

Do not commit exports, copied attachments, contact files, personal config files, or any Messages database files. The included `.gitignore` blocks the common sensitive paths and formats.

## Requirements

- macOS
- Python 3.9 or later
- Full Disk Access for the terminal or local agent reading `~/Library/Messages/chat.db`
- Contacts permission for name/phone/email resolution
- Xcode Command Line Tools for the optional Swift-based Apple Vision helper

## Install for Codex

```bash
git clone https://github.com/davidadamjeff/macos-messages-reader-skill.git
cd macos-messages-reader-skill
mkdir -p ~/.codex/skills
ln -s "$(pwd)/messenger-reader" ~/.codex/skills/messenger-reader
```

## Install for Claude Code

```bash
git clone https://github.com/davidadamjeff/macos-messages-reader-skill.git
cd macos-messages-reader-skill
mkdir -p ~/.claude/skills
ln -s "$(pwd)/messenger-reader" ~/.claude/skills/messenger-reader
```

Claude Code can invoke it automatically from the skill description or explicitly as `/messenger-reader`. The `agents/openai.yaml` file only provides optional Codex UI metadata and is not required by Claude Code.

Both integrations require a local macOS session with filesystem access and Full Disk Access. Cloud-only sessions cannot read `~/Library/Messages/chat.db` from your Mac.

## What stays local, and what does not

The database query, contact lookup, attachment copying, Apple Vision, and
document-text extraction all run locally. The project never writes to
`chat.db`.

An AI provider only sees data that you or an agent pass into its conversation.
For sensitive material, use the command-line interface and keep exports local.
Use `--redact-handles` before sharing an export, and never commit generated
exports, copied attachments, or a personal configuration file.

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
  --format compact \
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

## Analysis-ready exports

`compact` is the default JSON format. It keeps the underlying message data while omitting empty fields and including a `readme` plus a field legend in every export. Reactions are attached to their target messages, replies link to the message they answer, and optional `stats`/`sessions` blocks provide response-time, activity, and conversation-gap context without sending a separate analysis pass over raw data.

Use `--redact-handles` for exports leaving your machine. It masks phone numbers and email addresses in participant handles and message text. Use `--no-stats` to omit derived metrics and `--include-guids` only when Apple identifiers are needed for follow-up processing.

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
xcrun swiftc -typecheck messenger-reader/scripts/doc_text.swift
```

For user-facing setup and permission problems, see
[docs/troubleshooting.md](docs/troubleshooting.md).

## License

MIT
