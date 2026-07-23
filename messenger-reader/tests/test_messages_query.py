from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import gzip
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch
import zipfile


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
        streamtyped_blob("￼", mutable=False)
        + b"\x86\x92\x84\x96\x96\x14IMAudioTranscription\x86\x92\x84\x96\x96"
        + encoded_length(len(value))
        + value
        + b"\x86"
    )


def at(hour: int, minute: int = 0, second: int = 0, day: int = 1) -> dt.datetime:
    return dt.datetime(2026, 7, day, hour, minute, second, tzinfo=dt.timezone.utc)


def message(
    message_id: int,
    sender: str,
    when: dt.datetime,
    text: str = "hej",
    guid: str | None = None,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "message_id": message_id,
        "guid": guid or f"guid-{message_id}",
        "sender": sender,
        "dt": when,
        "date": when.isoformat(timespec="seconds"),
        "text": text,
        "message_type": "message",
        "tapback": None,
        "reactions": [],
        "attachments": [],
    }
    payload.update(extra)
    return payload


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
        self.assertIsNone(messages_query.extract_audio_transcription(streamtyped_blob("￼")))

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
            (1, "audio-guid", "￼", audio_transcription_blob(transcript), 1, 1, 1, None),
        )
        connection.execute("INSERT INTO chat_message_join VALUES (7, 1, 1)")

        messages = messages_query.get_messages_between(connection, 7, 10, None, None, "Me", "Contact")

        self.assertEqual(messages[0]["message_type"], "audio")
        self.assertEqual(messages[0]["text"], transcript)
        self.assertEqual(messages[0]["transcription"], transcript)

    def test_missing_optional_columns_do_not_break_the_query(self) -> None:
        """The in-memory schema above has no thread/edit/effect columns at all."""
        connection = messages_query.sqlite3.connect(":memory:")
        connection.row_factory = messages_query.sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, date INTEGER, is_from_me INTEGER);
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER);
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
            CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
            CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY);
            """
        )
        connection.execute("INSERT INTO message VALUES (1, 'Hej', 1, 0)")
        connection.execute("INSERT INTO chat_message_join VALUES (7, 1, 1)")

        messages = messages_query.get_messages_between(connection, 7, 10, None, None, "Me", "Contact")

        self.assertEqual(messages[0]["text"], "Hej")
        self.assertEqual(messages[0]["sender"], "Contact")
        self.assertIsNone(messages[0]["thread_originator_guid"])
        self.assertFalse(messages[0]["unsent"])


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
            "handles": ["+46700000002"],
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
            {"phones": ["+46 70 123 45 67"], "emails": ["contact@example.com"]}
        ]

        chats, notes = messages_query.find_chats(object(), "+46700000002", 10, True)

        self.assertEqual(chats, [email_chat, phone_chat])
        self.assertIn("Included additional chats matched through macOS Contacts identifiers.", notes)

    @patch.object(messages_query, "list_chats")
    def test_empty_chat_records_are_filtered_before_classification(self, list_chats) -> None:
        active_chat = {
            "chat_id": 38,
            "handles": ["+46700000001"],
            "last_date": "2026-07-02T10:00:00+02:00",
            "message_count": 12,
        }
        empty_chat = {
            "chat_id": 276,
            "handles": ["+46700000001", "contact@example.com"],
            "last_date": None,
            "message_count": 0,
        }
        list_chats.return_value = [active_chat, empty_chat]

        chats, notes = messages_query.find_chats(object(), "+46700000001", 10, False)

        self.assertEqual(chats, [active_chat])
        self.assertEqual(notes, [])


class LimitAndDateBoundTests(unittest.TestCase):
    def make_args(self, **overrides: object) -> argparse.Namespace:
        base = {"limit": None, "date_from": None, "date_to": None}
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_date_range_without_limit_exports_the_whole_range(self) -> None:
        args = self.make_args(date_from="2025-01-01")
        self.assertIsNone(messages_query.resolve_limit(args, {}))

    def test_config_limit_does_not_truncate_a_date_range(self) -> None:
        args = self.make_args(date_from="2025-01-01")
        self.assertIsNone(messages_query.resolve_limit(args, {"limit": 10}))

    def test_explicit_limit_still_wins_over_a_date_range(self) -> None:
        args = self.make_args(limit=25, date_from="2025-01-01")
        self.assertEqual(messages_query.resolve_limit(args, {}), 25)

    def test_zero_limit_means_unlimited(self) -> None:
        self.assertIsNone(messages_query.resolve_limit(self.make_args(limit=0), {}))

    def test_plain_request_falls_back_to_the_default_limit(self) -> None:
        self.assertEqual(
            messages_query.resolve_limit(self.make_args(), {}),
            messages_query.DEFAULT_LIMIT,
        )

    def test_end_of_day_bound_includes_the_final_second(self) -> None:
        upper = messages_query.parse_local_date_bound("2026-05-27", end_of_day=True)
        last_second = messages_query.datetime_to_apple_ns(
            dt.datetime(2026, 5, 27, 23, 59, 59).astimezone()
        )
        next_midnight = messages_query.datetime_to_apple_ns(
            dt.datetime(2026, 5, 28, 0, 0, 0).astimezone()
        )
        self.assertGreater(upper, last_second)
        self.assertLess(upper, next_midnight)


class ReactionFoldingTests(unittest.TestCase):
    def test_reaction_is_attached_to_its_target_and_leaves_the_timeline(self) -> None:
        target = message(1, "Me", at(10), "Vinprovningen", guid="target")
        reaction = message(2, "Contact", at(10, 5), "❤️", guid="r1")
        reaction["tapback"] = {"type": 2000, "name": "heart", "emoji": "❤️", "target_guid": "target", "removed": False}

        timeline, orphans = messages_query.fold_reactions([target, reaction])

        self.assertEqual([item["message_id"] for item in timeline], [1])
        self.assertEqual(timeline[0]["reactions"], [{"by": "Contact", "emoji": "❤️", "t": "2026-07-01 10:05:00"}])
        self.assertEqual(orphans, [])

    def test_removed_reaction_cancels_the_earlier_one(self) -> None:
        target = message(1, "Me", at(10), "Hej", guid="target")
        added = message(2, "Contact", at(10, 5), "❤️", guid="r1")
        added["tapback"] = {"type": 2000, "name": "heart", "emoji": "❤️", "target_guid": "target", "removed": False}
        removed = message(3, "Contact", at(10, 9), "removed ❤️", guid="r2")
        removed["tapback"] = {
            "type": 3000,
            "name": "removed_heart",
            "emoji": "removed ❤️",
            "target_guid": "target",
            "removed": True,
        }

        timeline, _ = messages_query.fold_reactions([target, added, removed])

        self.assertEqual(timeline[0]["reactions"], [])

    def test_reaction_with_target_outside_the_window_is_reported_not_dropped(self) -> None:
        reaction = message(2, "Contact", at(10, 5), "❤️", guid="r1")
        reaction["tapback"] = {"type": 2000, "name": "heart", "emoji": "❤️", "target_guid": "elsewhere", "removed": False}

        timeline, orphans = messages_query.fold_reactions([reaction])

        self.assertEqual(timeline, [])
        self.assertEqual(orphans[0]["target_guid"], "elsewhere")
        self.assertEqual(orphans[0]["emoji"], "❤️")

    def test_two_people_can_react_to_the_same_message(self) -> None:
        target = message(1, "Me", at(10), "Hej", guid="target")
        first = message(2, "Contact", at(10, 1), "❤️", guid="r1")
        first["tapback"] = {"type": 2000, "name": "heart", "emoji": "❤️", "target_guid": "target", "removed": False}
        second = message(3, "Third Participant", at(10, 2), "😂", guid="r2")
        second["tapback"] = {"type": 2003, "name": "haha", "emoji": "😂", "target_guid": "target", "removed": False}

        timeline, _ = messages_query.fold_reactions([target, first, second])

        self.assertEqual(
            sorted(entry["by"] for entry in timeline[0]["reactions"]),
            ["Contact", "Third Participant"],
        )


class ThreadAndTimingTests(unittest.TestCase):
    def test_reply_to_resolves_to_a_local_message_id(self) -> None:
        first = message(1, "Me", at(10), guid="a")
        second = message(2, "Contact", at(11), guid="b", thread_originator_guid="p:0/a")

        messages_query.resolve_threads([first, second])

        self.assertEqual(second["reply_to"], 1)

    def test_unknown_thread_origin_is_left_alone(self) -> None:
        only = message(1, "Me", at(10), guid="a", thread_originator_guid="missing")
        messages_query.resolve_threads([only])
        self.assertNotIn("reply_to", only)

    def test_reply_latency_is_recorded_only_on_turn_changes(self) -> None:
        first = message(1, "Me", at(10, 0))
        second = message(2, "Me", at(10, 1))
        third = message(3, "Contact", at(10, 6))

        messages_query.compute_timing([first, second, third])

        self.assertNotIn("reply_after_s", first)
        self.assertNotIn("reply_after_s", second)
        self.assertEqual(third["reply_after_s"], 300)

    def test_read_latency_uses_the_recipient_read_timestamp(self) -> None:
        sent = message(1, "Me", at(10, 0), read_at=at(10, 2))
        messages_query.compute_timing([sent])
        self.assertEqual(sent["read_after_s"], 120)


class SessionTests(unittest.TestCase):
    def test_a_long_silence_starts_a_new_session(self) -> None:
        messages = [
            message(1, "Me", at(9, 0)),
            message(2, "Contact", at(9, 30)),
            message(3, "Contact", at(20, 0)),
        ]

        sessions = messages_query.build_sessions(messages, gap_hours=6)

        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["count"], 2)
        self.assertEqual(sessions[0]["opened_by"], "Me")
        self.assertEqual(sessions[0]["closed_by"], "Contact")
        self.assertEqual(sessions[1]["count"], 1)
        self.assertAlmostEqual(sessions[1]["gap_before_h"], 10.5, places=1)

    def test_messages_inside_the_gap_stay_in_one_session(self) -> None:
        messages = [message(index, "Me", at(9, index * 10)) for index in range(1, 4)]
        sessions = messages_query.build_sessions(messages, gap_hours=6)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["ids"], [1, 3])


class StatsTests(unittest.TestCase):
    def test_stats_summarize_volume_latency_and_silence(self) -> None:
        messages = [
            message(1, "Me", at(9, 0), "hej på dig"),
            message(2, "Contact", at(9, 10), "hej", reply_after_s=600),
            message(3, "Me", at(9, 20, day=20), "länge sen"),
        ]
        sessions = messages_query.build_sessions(messages, gap_hours=6)

        stats = messages_query.build_stats(messages, sessions, [], silence_days=7)

        self.assertEqual(stats["totals"]["messages"], 3)
        self.assertEqual(stats["totals"]["by_sender"], {"Me": 2, "Contact": 1})
        self.assertEqual(stats["words_by_sender"]["Me"], 5)
        self.assertEqual(stats["reply_latency"]["by_sender"]["Contact"]["median_s"], 600)
        self.assertEqual(len(stats["silences"]), 1)
        self.assertEqual(stats["silences"][0]["first_after"], "Me")

    def test_overnight_gaps_do_not_pollute_reply_latency(self) -> None:
        messages = [
            message(1, "Me", at(9, 0)),
            message(2, "Contact", at(9, 5), reply_after_s=300),
            message(3, "Me", at(9, 10)),
            message(4, "Contact", at(23, 10), reply_after_s=50400),
        ]

        stats = messages_query.build_stats(messages, [], [], silence_days=7, session_gap_hours=6)

        contact_latency = stats["reply_latency"]["by_sender"]["Contact"]
        self.assertEqual(contact_latency["n"], 1)
        self.assertEqual(contact_latency["median_s"], 300)

    def test_attachment_coverage_buckets_sum_to_the_image_count(self) -> None:
        """Real exports have images with no local file at all; they must still be counted."""
        m = message(1, "Me", at(9, 0))
        m["attachments"] = [
            {"is_image": True, "path": "/x/a.jpg", "vision": {"ok": True}},
            {"is_image": True, "path": "/x/b.jpg", "vision": {"ok": False, "error": "File not found: /x/b.jpg"}},
            {"is_image": True, "path": "/x/c.jpg", "vision": {"ok": False, "error": "timed out"}},
            {"is_image": True, "path": None},
            {"is_image": True, "path": "/x/e.jpg"},
            {"is_image": False, "text": "pdf innehåll"},
        ]

        cov = messages_query.build_stats([m], [], [], silence_days=7)["attachment_coverage"]

        self.assertEqual(cov["images"], 5)
        self.assertEqual(cov["vision_ok"], 1)
        self.assertEqual(cov["file_missing"], 1)
        self.assertEqual(cov["vision_failed"], 1)
        self.assertEqual(cov["no_local_path"], 1)
        self.assertEqual(cov["vision_not_run"], 1)
        self.assertEqual(cov["text_extracted"], 1)
        buckets = ("vision_ok", "file_missing", "vision_failed", "no_local_path", "vision_not_run")
        self.assertEqual(sum(cov[k] for k in buckets), cov["images"])

    def test_reactions_are_counted_per_person(self) -> None:
        target = message(1, "Me", at(9, 0))
        target["reactions"] = [{"by": "Contact", "emoji": "❤️", "t": "2026-07-01 09:01:00"}]
        stats = messages_query.build_stats([target], [], [], silence_days=7)
        self.assertEqual(stats["reactions_given"], {"Contact": {"❤️": 1}})
        self.assertEqual(stats["totals"]["reactions"], 1)


class SummaryInfoTests(unittest.TestCase):
    def test_retracted_message_is_detected(self) -> None:
        blob = plistlib.dumps({"rp": [0]}, fmt=plistlib.FMT_BINARY)
        self.assertEqual(messages_query.parse_message_summary_info(blob), {"unsent": True})

    def test_edit_history_is_decoded_into_versions(self) -> None:
        blob = plistlib.dumps(
            {"ec": {"0": [{"t": streamtyped_blob("Första")}, {"t": streamtyped_blob("Andra")}]}},
            fmt=plistlib.FMT_BINARY,
        )
        self.assertEqual(
            messages_query.parse_message_summary_info(blob),
            {"edit_versions": ["Första", "Andra"]},
        )

    def test_plain_message_has_no_summary(self) -> None:
        self.assertIsNone(messages_query.parse_message_summary_info(None))
        self.assertIsNone(messages_query.parse_message_summary_info(b"not a plist"))

    def test_link_balloon_payload_yields_a_url(self) -> None:
        blob = plistlib.dumps(
            {"$objects": ["$null", "https://example.com/artikel", "En rubrik"]},
            fmt=plistlib.FMT_BINARY,
        )
        self.assertEqual(
            messages_query.parse_balloon_payload(blob),
            {"url": "https://example.com/artikel", "title": "En rubrik"},
        )

    def test_archiver_key_never_wins_the_title_on_length(self) -> None:
        """Seen in real data: RichLinkImageAttachmentSubstitute beat the real title."""
        blob = plistlib.dumps(
            {"$objects": ["$null", "https://forms.office.com/x", "RichLinkImageAttachmentSubstitute"]},
            fmt=plistlib.FMT_BINARY,
        )
        self.assertEqual(
            messages_query.parse_balloon_payload(blob),
            {"url": "https://forms.office.com/x"},
        )

    def test_balloon_without_a_url_is_not_reported_as_a_link(self) -> None:
        """A Find My balloon has payload keys but no link; it must not fake one."""
        blob = plistlib.dumps(
            {"$objects": ["$null", "?FindMyMessagePayloadVersionKey=v0&FindMyMessagePayloadKey=x"]},
            fmt=plistlib.FMT_BINARY,
        )
        self.assertIsNone(messages_query.parse_balloon_payload(blob))

    def test_ordinary_prose_titles_survive_the_filter(self) -> None:
        for title in [
            "Utrustad med tvättmaskin och torktumlare.",
            "d-c-fix-självhäftande film, stenar, memy, beige",
            "Kundundersökning Norrskenet",
            "Flashback Forum - Sökresultat",
            "Bolagsverket",
        ]:
            self.assertTrue(messages_query.is_link_title(title), title)

    def test_archiver_internals_are_rejected(self) -> None:
        """Every one of these beat a real title in an actual export."""
        for title in [
            "NSKeyedArchiver",
            "RichLinkImageAttachmentSubstitute",
            "image/vnd.microsoft.icon",
            "?FindMyMessagePayloadVersionKey=v0",
            "FindMyMessagePayloadKey",
        ]:
            self.assertFalse(messages_query.is_link_title(title), title)

    def test_effect_and_balloon_ids_are_normalized(self) -> None:
        self.assertEqual(
            messages_query.normalize_expressive("com.apple.MobileSMS.expressivesend.impact"),
            "impact",
        )
        self.assertEqual(
            messages_query.normalize_expressive("com.apple.messages.effect.CKConfettiEffect"),
            "confetti",
        )
        self.assertEqual(
            messages_query.normalize_balloon("com.apple.messages.URLBalloonProvider"),
            "link",
        )


class CompactOutputTests(unittest.TestCase):
    def test_plain_message_carries_only_four_fields(self) -> None:
        item = messages_query.compact_message(
            message(1, "Me", at(10), "Hej"), include_guids=False, redact=False, default_service="iMessage"
        )
        self.assertEqual(set(item), {"id", "t", "s", "text"})
        self.assertEqual(item["t"], "2026-07-01 10:00:00")

    def test_service_only_appears_when_it_differs_from_the_default(self) -> None:
        same = messages_query.compact_message(
            message(1, "Me", at(10), service="iMessage"), False, False, "iMessage"
        )
        different = messages_query.compact_message(
            message(2, "Me", at(10), service="SMS"), False, False, "iMessage"
        )
        self.assertNotIn("service", same)
        self.assertEqual(different["service"], "SMS")

    def test_extras_are_emitted_when_present(self) -> None:
        rich = message(3, "Contact", at(10), "Kolla", reply_to=1, reply_after_s=42)
        rich["reactions"] = [{"by": "Me", "emoji": "😂", "t": "2026-07-01 10:01:00"}]
        rich["unsent"] = False
        rich["expressive"] = "impact"

        item = messages_query.compact_message(rich, False, False, None)

        self.assertEqual(item["reply_to"], 1)
        self.assertEqual(item["reply_after_s"], 42)
        self.assertEqual(item["reactions"], [{"by": "Me", "emoji": "😂"}])
        self.assertEqual(item["effect"], "impact")
        self.assertNotIn("unsent", item)

    def test_voice_message_without_transcription_is_explicit(self) -> None:
        voice = message(4, "Contact", at(10), "", message_type="audio", transcription=None)
        item = messages_query.compact_message(voice, False, False, None)
        self.assertEqual(item["kind"], "voice")
        self.assertIsNone(item["transcript"])

    def test_redaction_masks_identifiers_in_text_and_handles(self) -> None:
        item = messages_query.compact_message(
            message(5, "Me", at(10), "ring 070-000 00 00 eller contact@example.com"),
            False,
            True,
            None,
        )
        self.assertNotIn("070", item["text"])
        self.assertNotIn("contact@example.com", item["text"])
        self.assertEqual(messages_query.redact_identifier("+46700000000"), "[phone…000]")
        self.assertEqual(messages_query.redact_identifier("contact@example.com"), "[email]@example.com")

    def test_compact_payload_is_valid_json_and_omits_empty_blocks(self) -> None:
        chat = {"title": "Contact", "handles": ["+46700000000"], "service_name": "iMessage"}
        payload = messages_query.build_compact_payload(
            "~/Library/Messages/chat.db",
            chat,
            [{"chat_id": 76}],
            [message(1, "Me", at(10), "Hej", service="iMessage")],
            [],
            None,
            [],
            [],
            "Me",
            "Contact",
            None,
            None,
            "none",
            None,
            False,
            False,
        )
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertIn(messages_query.SCHEMA_VERSION, encoded)
        self.assertNotIn("stats", payload)
        self.assertNotIn("sessions", payload)
        self.assertEqual(payload["participants"]["Contact"]["handles"], ["+46700000000"])


class AttachmentTests(unittest.TestCase):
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

            messages_query.extract_attachments(messages, str(root / "exported"), "Contact", str(root))

            attachment = messages[0]["attachments"][0]
            exported = Path(attachment["exported_path"])
            self.assertTrue(source.exists())
            self.assertEqual(exported.read_bytes(), b"image-data")
            self.assertEqual(exported.relative_to((root / "exported").resolve()).parts[:2], ("Contact", "42"))
            self.assertEqual(attachment["exported_rel"], "exported/Contact/42/7-photo.jpg")

    def test_vision_runs_one_batched_process_for_all_images(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for index in range(3):
                image = root / f"pic{index}.jpg"
                image.write_bytes(b"x")
                paths.append(str(image))
            messages = [
                {"attachments": [{"path": path, "is_image": True} for path in paths]}
            ]
            batch = {
                "results": [
                    {"ok": True, "path": path, "labels": [{"label": "dog", "confidence": 0.9}], "texts": [], "face_count": 1}
                    for path in paths
                ]
            }

            with patch.object(messages_query.subprocess, "run") as run:
                run.return_value = messages_query.subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(batch), stderr=""
                )
                messages_query.add_vision_descriptions(messages)

            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.kwargs["input"], "\n".join(paths))
            for attachment in messages[0]["attachments"]:
                self.assertTrue(attachment["vision"]["ok"])

    def test_large_batches_are_split_into_chunks(self) -> None:
        paths = [f"/tmp/pic{index}.jpg" for index in range(45)]

        def fake_run(cmd, **kwargs):
            sent = kwargs["input"].split("\n")
            results = [{"ok": True, "path": path, "labels": [], "texts": [], "face_count": 0} for path in sent]
            return messages_query.subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps({"results": results}), stderr=""
            )

        with patch.object(messages_query.subprocess, "run", side_effect=fake_run) as run:
            results = messages_query.run_swift_batch("vision_describe.swift", paths, chunk_size=20)

        self.assertEqual(run.call_count, 3)
        self.assertEqual(len(results), 45)
        self.assertTrue(all(results[path]["ok"] for path in paths))

    def test_one_slow_chunk_does_not_discard_the_others(self) -> None:
        """A single batch used to mean one timeout threw away every result."""
        paths = [f"/tmp/pic{index}.jpg" for index in range(6)]
        calls = {"n": 0}

        def fake_run(cmd, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise messages_query.subprocess.TimeoutExpired(cmd, 60)
            sent = kwargs["input"].split("\n")
            results = [{"ok": True, "path": path, "labels": [], "texts": [], "face_count": 0} for path in sent]
            return messages_query.subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps({"results": results}), stderr=""
            )

        with patch.object(messages_query.subprocess, "run", side_effect=fake_run):
            results = messages_query.run_swift_batch("vision_describe.swift", paths, chunk_size=2)

        survived = [path for path in paths if results[path].get("ok")]
        lost = [path for path in paths if "timed out" in str(results[path].get("error", ""))]
        self.assertEqual(len(survived), 4)
        self.assertEqual(len(lost), 2)

    def test_vision_output_is_compacted_for_the_export(self) -> None:
        payload = {
            "ok": True,
            "labels": [{"label": "dog", "confidence": 0.9}, {"label": "grass", "confidence": 0.4}],
            "texts": [{"text": "OPEN", "confidence": 0.8}],
            "face_count": 2,
        }
        self.assertEqual(
            messages_query.compact_vision(payload),
            {"labels": ["dog", "grass"], "ocr": ["OPEN"], "faces": 2},
        )

    def test_docx_text_is_extracted_without_external_tools(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "note.docx"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "word/document.xml",
                    "<w:document><w:body><w:p><w:r><w:t>Hej</w:t></w:r>"
                    "<w:r><w:t>världen</w:t></w:r></w:p></w:body></w:document>",
                )
            self.assertEqual(messages_query.read_docx_text(str(path), 2000), "Hej världen")

    def test_document_text_limit_is_applied(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "note.txt"
            path.write_text("a" * 500, encoding="utf-8")
            self.assertEqual(len(messages_query.read_plain_text(str(path), 100)), 100)


if __name__ == "__main__":
    unittest.main()
