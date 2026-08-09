# Troubleshooting

## “Unable to open database file” or “authorization denied”

The terminal, Codex app, or Claude Code host needs **Full Disk Access**.

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Enable the app that starts `messages_query.py`.
3. Fully quit and reopen that app, then retry the command.

Do not copy only `chat.db` as a workaround. Recent Messages data can live in its
SQLite WAL files; the reader opens the live database read-only instead.

## A contact name finds nothing or finds the wrong person

Start by searching with an exact phone number or email address. For a name,
include `--resolve-contacts` so the reader can map the person to all phone and
email identifiers stored in macOS Contacts.

```bash
python3 messenger-reader/scripts/messages_query.py \
  --contact "Alex" \
  --resolve-contacts \
  --list-chats
```

If Contacts access is denied, enable it in **System Settings → Privacy &
Security → Contacts**, or use a phone number/email address instead.

## The result is empty or excludes messages I expected

- `--limit N` wins over date filters. Use `--limit 0` to export an entire date
  range.
- Group chats are excluded by default. Add `--include-group-chats` deliberately.
- A person can have separate SMS, iMessage, phone, and email threads. Add
  `--resolve-contacts --include-all-matching-chats` to merge matching one-to-one
  histories.
- Use `--list-chats` before exporting when the contact is ambiguous.

## Attachments are missing or image analysis fails

Messages attachments may be offloaded by iCloud. A missing local file is normal
and is reported in the attachment coverage statistics. Download the attachment
in Messages, then run the export again.

For Vision or document extraction, ensure Xcode Command Line Tools are
installed:

```bash
xcode-select --install
```

Large image exports are slow. Start with a small date range or `--limit 10`,
then expand once the output looks correct.

## An export contains more personal data than expected

Use a narrower contact, date range, and limit. Add `--redact-handles` before an
export leaves your machine. The scripts are local and read-only, but any output
you paste into an AI conversation is governed by that provider’s privacy policy.
