# macOS Messages Notes

## Database

Default database path:

```text
~/Library/Messages/chat.db
```

Open it read-only. Messages may keep recent writes in WAL files, so use SQLite `mode=ro` rather than copying only `chat.db`.

Useful tables:

- `chat`: chat metadata (`ROWID`, `guid`, `chat_identifier`, `display_name`, `service_name`)
- `message`: message rows (`text`, `attributedBody`, `date`, `is_from_me`, `handle_id`, `associated_message_type`, `associated_message_guid`)
- `handle`: remote participant identifiers (`id`, usually phone/email)
- `chat_message_join`: chat-message relation
- `chat_handle_join`: chat-handle relation
- `attachment` and `message_attachment_join`: files attached to messages

Message dates are normally nanoseconds since `2001-01-01T00:00:00Z`. Older rows or related tables can store seconds, so conversion should be heuristic.

The same person may have separate SMS/iMessage chats for phone numbers and email addresses. Resolve all macOS Contacts identifiers, merge matching one-to-one chats, and deduplicate events by message GUID with `ROWID` as fallback.

Messages can retain empty legacy rows in `chat` whose handles suggest a group even though `chat_message_join` contains no messages for that row. Exclude rows with a joined message count of zero before classifying a chat as one-to-one or group.

Some attributed-body payloads may be gzip-compressed. Decompress payloads beginning with the `1f 8b` signature before plist or streamtyped parsing.

## Voice Messages

Native Messages voice notes use `message.is_audio_message = 1`, usually have `message.text` set to the object-replacement character `U+FFFC`, and link to an attachment with UTI `com.apple.coreaudio-format`. When Messages has generated a transcript, it is stored as the UTF-8 `IMAudioTranscription` attribute inside the streamtyped `message.attributedBody` BLOB.

Expose a stored transcript in `text` and in explicit transcription fields. A missing attribute means no Apple transcript is available; ordinary MP3/M4A attachments with `is_audio_message = 0` are audio files, not native voice notes.

## Permissions

Common blockers:

- `unable to open database file`: give the terminal/Codex app Full Disk Access in macOS System Settings.
- Contact name lookup fails: give Contacts access to the terminal/Codex app, or query by phone/email instead of first name.
- Image description fails: confirm Command Line Tools are installed and `swift` can run.

## Tapbacks

Common `associated_message_type` values:

- `2000`: heart
- `2001`: thumbs up
- `2002`: thumbs down
- `2003`: haha
- `2004`: emphasis
- `2005`: question
- `3000` through `3005`: removed versions of the same reactions
