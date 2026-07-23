# macOS Messages Notes

## Database

Default database path:

```text
~/Library/Messages/chat.db
```

Open it read-only. Messages may keep recent writes in WAL files, so use SQLite `mode=ro` rather than copying only `chat.db`.

Useful tables:

- `chat`: chat metadata (`ROWID`, `guid`, `chat_identifier`, `display_name`, `service_name`)
- `message`: message rows (see the column list below)
- `handle`: remote participant identifiers (`id`, usually phone/email)
- `chat_message_join`: chat-message relation
- `chat_handle_join`: chat-handle relation
- `attachment` and `message_attachment_join`: files attached to messages

Message dates are normally nanoseconds since `2001-01-01T00:00:00Z`. Older rows or related tables can store seconds, so conversion should be heuristic.

The same person may have separate SMS/iMessage chats for phone numbers and email addresses. Resolve all macOS Contacts identifiers, merge matching one-to-one chats, and deduplicate events by message GUID with `ROWID` as fallback.

Messages can retain empty legacy rows in `chat` whose handles suggest a group even though `chat_message_join` contains no messages for that row. Exclude rows with a joined message count of zero before classifying a chat as one-to-one or group.

Some attributed-body payloads may be gzip-compressed. Decompress payloads beginning with the `1f 8b` signature before plist or streamtyped parsing.

## Message Columns Worth Reading

Beyond `text`, `attributedBody`, `date`, `is_from_me` and `handle_id`:

- `date_read`, `date_delivered`: receipt timestamps. `date_read` on an outgoing message is when the recipient read it, which is the strongest available latency signal.
- `thread_originator_guid`: the message an inline reply answers. Without it a reply reads as a non sequitur. The value may carry a `p:0/` or `bp:0/` prefix that must be stripped before matching against `guid`.
- `message_summary_info`: binary plist holding edit and unsend records. `rp` is a list of retracted part indices, so a non-empty `rp` means the message was unsent. `ec` is an edit chain keyed by part index; each entry has a typedstream copy of that version under `t`. Both keys are absent on ordinary messages.
- `date_edited`: when the message was last edited.
- `expressive_send_style_id`: send effects, e.g. `com.apple.MobileSMS.expressivesend.impact` or `com.apple.messages.effect.CKConfettiEffect`.
- `balloon_bundle_id` and `payload_data`: app messages and rich link previews. `com.apple.messages.URLBalloonProvider` marks a link preview whose URL and title live in the `payload_data` NSKeyedArchiver plist. Link previews also show up in `attachment` rows with an opaque dynamic UTI such as `dyn.age81a5…`, so read the balloon payload rather than trying to interpret that attachment.

Not every column exists on every macOS version. Probe with `PRAGMA table_info(message)` and fall back to `NULL AS <column>`; the `handle` join must also be made conditional, since a schema without `handle_id` breaks the join itself, not just the select list.

## Voice Messages

Native Messages voice notes use `message.is_audio_message = 1`, usually have `message.text` set to the object-replacement character `U+FFFC`, and link to an attachment with UTI `com.apple.coreaudio-format`. When Messages has generated a transcript, it is stored as the UTF-8 `IMAudioTranscription` attribute inside the streamtyped `message.attributedBody` BLOB.

Expose a stored transcript in `text` and mark whether one existed. A missing attribute means no Apple transcript is available; ordinary MP3/M4A attachments with `is_audio_message = 0` are audio files, not native voice notes.

## Tapbacks

Common `associated_message_type` values:

- `2000`: heart
- `2001`: thumbs up
- `2002`: thumbs down
- `2003`: haha
- `2004`: emphasis
- `2005`: question
- `3000` through `3005`: removed versions of the same reactions

A tapback is stored as its own `message` row pointing at `associated_message_guid`. It is an annotation on a turn, not a turn, so an export should attach it to the target message. A removal event cancels the matching reaction from the same sender; keep only the latest event per sender and reaction type. Custom emoji reactions fall outside the numeric range and must be read from the message body.

## Performance

Swift helper scripts are interpreted, costing roughly half a second of startup per invocation. Running one per image turns a few hundred attachments into minutes of pure process startup, so the helpers accept a batch of paths on stdin and emit one result per path.

Do not send everything in one process either. Vision on a full-size photo with accurate OCR measured well over five seconds, so a whole-export batch can exceed its timeout and discard every result with it. Work in chunks so one slow file only costs its own chunk.

Many attachments in an old conversation may not be on disk because iCloud has offloaded them. That is normal, not an export failure, so report it rather than letting it look like Vision silently produced nothing.

## Permissions

Common blockers:

- `unable to open database file` or `authorization denied`: give the terminal/Codex app Full Disk Access in macOS System Settings.
- Contact name lookup fails: give Contacts access to the terminal/Codex app, or query by phone/email instead of first name.
- Image description fails: confirm Command Line Tools are installed and `swift` can run.
