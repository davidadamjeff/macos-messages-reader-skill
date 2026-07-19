import importlib.util
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "scripts" / "messages_query.py"
SPEC = importlib.util.spec_from_file_location("messages_query", SCRIPT)
assert SPEC and SPEC.loader
messages_query = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(messages_query)


def encoded_length(length: int) -> bytes:
    if length <= 0x7F:
        return bytes([length])
    if length <= 0xFFFF:
        return b"\x81" + length.to_bytes(2, "little")
    return b"\x82" + length.to_bytes(4, "little")


def streamtyped_blob(text: str, mutable: bool = True) -> bytes:
    value = text.encode("utf-8")
    class_name = b"NSMutableAttributedString\x00" if mutable else b"NSAttributedString\x00"
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84"
        + class_name
        + b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x95\x84\x01+"
        + encoded_length(len(value))
        + value
        + b"\x86\x84\x02iI\x01"
    )


def audio_transcription_blob(text: str) -> bytes:
    value = text.encode("utf-8")
    return (
        streamtyped_blob("\uFFFC", mutable=False)
        + b"\x86\x92\x84\x96\x96\x14IMAudioTranscription\x86\x92\x84\x96\x96"
        + encoded_length(len(value))
        + value
        + b"\x86"
    )


class StreamtypedExtractionTests(unittest.TestCase):
    def test_short_text_does_not_return_internal_class_name(self) -> None:
        self.assertEqual(
            messages_query.extract_attributed_text(streamtyped_blob("Precis.")),
            "Precis.",
        )

    def test_emoji_only_text_is_preserved(self) -> None:
        self.assertEqual(
            messages_query.extract_attributed_text(streamtyped_blob("😀😁")),
            "😀😁",
        )

    def test_skin_tone_emoji_are_preserved(self) -> None:
        self.assertEqual(
            messages_query.extract_attributed_text(streamtyped_blob("💪🏼🙌🏼", mutable=False)),
            "💪🏼🙌🏼",
        )

    def test_multibyte_length_does_not_leak_into_text(self) -> None:
        text = "Å" * 80
        self.assertEqual(
            messages_query.extract_attributed_text(streamtyped_blob(text)),
            text,
        )

    def test_gzip_compressed_streamtyped_text(self) -> None:
        blob = gzip.compress(streamtyped_blob("Komprimerat 😀"))
        self.assertEqual(
            messages_query.extract_attributed_text(blob),
            "Komprimerat 😀",
        )

    def test_audio_transcription_attribute_is_decoded(self) -> None:
        text = "Ett transkriberat röstmeddelande 🎙️"
        self.assertEqual(
            messages_query.extract_audio_transcription(audio_transcription_blob(text)),
            text,
        )

    def test_long_audio_transcription_uses_multibyte_length(self) -> None:
        text = "Det här är en längre transkribering. " * 12
        self.assertEqual(
            messages_query.extract_audio_transcription(audio_transcription_blob(text)),
            text.strip(),
        )

    def test_audio_transcription_is_none_when_attribute_is_absent(self) -> None:
        self.assertIsNone(messages_query.extract_audio_transcription(streamtyped_blob("\uFFFC")))

    def test_gzip_compressed_audio_transcription(self) -> None:
        text = "Komprimerad Apple-transkribering"
        self.assertEqual(
            messages_query.extract_audio_transcription(gzip.compress(audio_transcription_blob(text))),
            text,
        )


class AudioMessageOutputTests(unittest.TestCase):
    def test_stored_transcription_becomes_message_text_and_metadata(self) -> None:
        connection = messages_query.sqlite3.connect(":memory:")
        connection.row_factory = messages_query.sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE message (
                ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, attributedBody BLOB,
                date INTEGER, is_from_me INTEGER, is_audio_message INTEGER, handle_id INTEGER
            );
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER);
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
            CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
            CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY);
            """
        )
        transcript = "Hej från ett voice message"
        connection.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "audio-guid", "\uFFFC", audio_transcription_blob(transcript), 1, 1, 1, None),
        )
        connection.execute("INSERT INTO chat_message_join VALUES (7, 1, 1)")

        messages = messages_query.get_messages_between(connection, 7, 10, None, None, "Me", "Contact")

        self.assertEqual(messages[0]["message_type"], "audio")
        self.assertEqual(messages[0]["text"], transcript)
        self.assertEqual(messages[0]["transcription"], transcript)
        self.assertEqual(messages[0]["transcription_source"], "apple_messages")
        self.assertTrue(messages[0]["transcription_available"])


class MergeTests(unittest.TestCase):
    def test_unique_chats_preserves_first_occurrence(self) -> None:
        chats = [
            {"chat_id": 10, "title": "phone"},
            {"chat_id": 10, "title": "duplicate"},
            {"chat_id": 11, "title": "email"},
        ]
        self.assertEqual(
            messages_query.unique_chats(chats),
            [chats[0], chats[2]],
        )

    def test_messages_are_deduplicated_by_guid(self) -> None:
        messages = [
            {"message_id": 1, "guid": "same", "text": "Hej"},
            {"message_id": 2, "guid": "same", "text": "Hej"},
            {"message_id": 3, "guid": "other", "text": "Hallå"},
        ]
        self.assertEqual(
            messages_query.deduplicate_messages(messages),
            [messages[0], messages[2]],
        )

    def test_messages_fall_back_to_rowid(self) -> None:
        messages = [
            {"message_id": 7, "guid": None, "text": "Hej"},
            {"message_id": 7, "guid": None, "text": "Hej"},
        ]
        self.assertEqual(messages_query.deduplicate_messages(messages), [messages[0]])

    @patch.object(messages_query, "lookup_contacts")
    @patch.object(messages_query, "list_chats")
    def test_contact_resolution_adds_other_identifiers(self, list_chats, lookup_contacts) -> None:
        phone_chat = {
            "chat_id": 10,
            "handles": ["+12025550100"],
            "last_date": "2026-07-01T10:00:00+02:00",
            "message_count": 5,
        }
        email_chat = {
            "chat_id": 11,
            "handles": ["contact@example.com"],
            "last_date": "2026-07-02T10:00:00+02:00",
            "message_count": 3,
        }
        list_chats.side_effect = [[phone_chat], [phone_chat, email_chat]]
        lookup_contacts.return_value = [
            {"phones": ["+1 202 555 0100"], "emails": ["contact@example.com"]}
        ]

        chats, notes = messages_query.find_chats(object(), "+12025550100", 10, True)

        self.assertEqual(chats, [email_chat, phone_chat])
        self.assertIn("Included additional chats matched through macOS Contacts identifiers.", notes)

    @patch.object(messages_query, "list_chats")
    def test_empty_chat_records_are_filtered_before_classification(self, list_chats) -> None:
        active_chat = {
            "chat_id": 38,
            "handles": ["+12025550100"],
            "last_date": "2026-07-02T10:00:00+02:00",
            "message_count": 12,
        }
        empty_chat = {
            "chat_id": 276,
            "handles": ["+12025550100", "contact@example.com"],
            "last_date": None,
            "message_count": 0,
        }
        list_chats.return_value = [active_chat, empty_chat]

        chats, notes = messages_query.find_chats(object(), "+12025550100", 10, False)

        self.assertEqual(chats, [active_chat])
        self.assertEqual(notes, [])


class ConfigAndAttachmentTests(unittest.TestCase):
    def test_config_loads_attachment_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"attachment_mode": "both", "me_name": "Me"}), encoding="utf-8")
            self.assertEqual(
                messages_query.load_config(str(path)),
                {"attachment_mode": "both", "me_name": "Me"},
            )

    def test_unknown_config_key_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"private_phone": "+461234"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unknown config keys"):
                messages_query.load_config(str(path))

    def test_describe_images_combines_with_extract_mode(self) -> None:
        self.assertEqual(messages_query.effective_attachment_mode("extract", True), "both")

    def test_attachment_extraction_copies_without_moving_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "photo.jpg"
            source.write_bytes(b"image-data")
            messages = [
                {
                    "message_id": 42,
                    "attachments": [
                        {
                            "attachment_id": 7,
                            "path": str(source),
                            "transfer_name": "photo.jpg",
                        }
                    ],
                }
            ]

            messages_query.extract_attachments(messages, str(root / "exported"), "Contact")

            attachment = messages[0]["attachments"][0]
            exported = Path(attachment["exported_path"])
            self.assertTrue(source.exists())
            self.assertEqual(exported.read_bytes(), b"image-data")
            self.assertEqual(exported.relative_to((root / "exported").resolve()).parts[:2], ("Contact", "42"))


if __name__ == "__main__":
    unittest.main()
