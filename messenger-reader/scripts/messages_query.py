#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import urllib.parse
import zipfile


APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)
DEFAULT_DB = "~/Library/Messages/chat.db"
DEFAULT_ME_NAME = "Me"
DEFAULT_LIMIT = 10
DEFAULT_SESSION_GAP_HOURS = 6.0
DEFAULT_SILENCE_DAYS = 7
DEFAULT_DOC_TEXT_CHARS = 2000
# Vision on a full-size photo with accurate OCR measured well over 5s, so the
# per-item budget is generous; the chunk size caps what one timeout can discard.
SWIFT_TIMEOUT_PER_ITEM = 30
SWIFT_CHUNK_SIZE = 20
SCHEMA_VERSION = "messenger-reader/2-compact"
ATTACHMENT_MODES = ("none", "vision", "extract", "both")
OUTPUT_FORMATS = ("compact", "text", "json")
CONFIG_KEYS = {
    "attachment_mode",
    "attachments_dir",
    "db",
    "doc_text_chars",
    "format",
    "include_all_matching_chats",
    "include_group_chats",
    "include_guids",
    "limit",
    "me_name",
    "output_dir",
    "redact_handles",
    "resolve_contacts",
    "session_gap_hours",
    "silence_days",
    "stats",
}
IMAGE_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}
DOCUMENT_TEXT_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".vcf", ".csv", ".rtf"}

TAPBACKS = {
    2000: ("heart", "❤️"),
    2001: ("thumbs_up", "👍"),
    2002: ("thumbs_down", "👎"),
    2003: ("haha", "😂"),
    2004: ("emphasis", "‼️"),
    2005: ("question", "❓"),
    3000: ("removed_heart", "removed ❤️"),
    3001: ("removed_thumbs_up", "removed 👍"),
    3002: ("removed_thumbs_down", "removed 👎"),
    3003: ("removed_haha", "removed 😂"),
    3004: ("removed_emphasis", "removed ‼️"),
    3005: ("removed_question", "removed ❓"),
}

SMILEY_PATTERNS = [
    (re.compile(r"(?<!\S)<3(?!\S)"), "❤️"),
    (re.compile(r"(?<!\S):-?\)(?!\S)"), "🙂"),
    (re.compile(r"(?<!\S):-?\((?!\S)"), "🙁"),
    (re.compile(r"(?<!\S);-?\)(?!\S)"), "😉"),
    (re.compile(r"(?<!\S):-?[dD](?!\S)"), "😄"),
    (re.compile(r"(?<!\S):-?[pP](?!\S)"), "😛"),
    (re.compile(r"(?<!\S):-?/(?!\S)"), "😕"),
    (re.compile(r"(?<!\S):-?\|(?!\S)"), "😐"),
    (re.compile(r"(?<!\S):'\((?!\S)"), "😢"),
]

BALLOON_APPS = {
    "com.apple.messages.URLBalloonProvider": "link",
    "com.apple.DigitalTouchBalloonProvider": "digital-touch",
    "com.apple.Handwriting.HandwritingProvider": "handwriting",
    "com.apple.PassbookUIService.PeerPaymentMessagesExtension": "apple-pay",
    "com.apple.messages.PollsBalloonProvider": "poll",
    "com.apple.SharedWithYou.SWHighlightBalloonProvider": "shared-with-you",
}

REDACTED_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s\-()]{6,}\d(?!\w)")
REDACTED_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def eprint(*parts: object) -> None:
    print(*parts, file=sys.stderr)


def load_config(path: str | None) -> dict[str, object]:
    if not path:
        return {}
    resolved = Path(expand_local_path(path) or "")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Config file not found: {resolved}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON config {resolved}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Config must contain a JSON object.")
    unknown = sorted(set(payload) - CONFIG_KEYS)
    if unknown:
        raise ValueError("Unknown config keys: " + ", ".join(unknown))
    mode = payload.get("attachment_mode", "none")
    if mode not in ATTACHMENT_MODES:
        raise ValueError("attachment_mode must be one of: " + ", ".join(ATTACHMENT_MODES))
    output_format = payload.get("format", "compact")
    if output_format not in OUTPUT_FORMATS:
        raise ValueError("format must be one of: " + ", ".join(OUTPUT_FORMATS))
    return payload


def expand_local_path(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip()
    if raw.startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        raw = urllib.parse.unquote(parsed.path)
    return os.path.expandvars(os.path.expanduser(raw))


def sqlite_uri(path: str) -> str:
    return "file:" + urllib.parse.quote(path, safe="/") + "?mode=ro"


def connect_readonly(db_path: str) -> sqlite3.Connection:
    resolved = expand_local_path(db_path) or ""
    if not os.path.exists(resolved):
        raise FileNotFoundError(f"Messages database not found: {resolved}")
    conn = sqlite3.connect(sqlite_uri(resolved), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def optional_col(columns: set[str], alias: str, column: str) -> str:
    if column in columns:
        return f"{alias}.{column} AS {column}"
    return f"NULL AS {column}"


def apple_time_to_datetime(value: int | float | None) -> dt.datetime | None:
    if value is None:
        return None
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None
    if raw == 0:
        return None

    abs_raw = abs(raw)
    if abs_raw > 10_000_000_000:
        seconds = raw / 1_000_000_000
    else:
        seconds = raw
    return APPLE_EPOCH + dt.timedelta(seconds=seconds)


def iso_local(value: int | float | None) -> str | None:
    when = apple_time_to_datetime(value)
    if when is None:
        return None
    return when.astimezone().isoformat(timespec="seconds")


def local_datetime(value: int | float | None) -> dt.datetime | None:
    when = apple_time_to_datetime(value)
    if when is None:
        return None
    return when.astimezone()


def compact_time(when: dt.datetime | None) -> str | None:
    if when is None:
        return None
    return when.strftime("%Y-%m-%d %H:%M:%S")


def display_time(value: int | float | None) -> str:
    when = apple_time_to_datetime(value)
    if when is None:
        return "unknown time"
    return when.astimezone().strftime("%Y-%m-%d %H:%M")


def normalize_phone(value: str) -> str:
    return re.sub(r"\D+", "", value)


def comparable_identifier(value: str) -> str:
    lowered = value.lower().strip()
    if "@" in lowered:
        return lowered
    return normalize_phone(lowered)


def safe_filename_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9ÅÄÖåäö_-]+", "-", value.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    return cleaned or "unknown"


def bound_label(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    raw = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    try:
        return dt.datetime.fromisoformat(raw).date().isoformat()
    except ValueError:
        return safe_filename_part(raw)


def today_label() -> str:
    return dt.datetime.now().astimezone().date().isoformat()


def redact_identifier(value: str | None) -> str | None:
    if not value:
        return value
    raw = str(value)
    if "@" in raw:
        domain = raw.split("@", 1)[1]
        return f"[email]@{domain}"
    digits = normalize_phone(raw)
    if len(digits) >= 4:
        return f"[phone…{digits[-3:]}]"
    return "[identifier]"


def redact_text(value: str | None) -> str | None:
    if not value:
        return value
    text = REDACTED_EMAIL.sub("[email]", value)
    text = REDACTED_PHONE.sub("[phone]", text)
    return text


def extract_attributed_text(blob: bytes | None) -> str | None:
    if not blob:
        return None
    data = bytes(blob)
    if data.startswith(b"\x1f\x8b"):
        try:
            data = gzip.decompress(data)
        except OSError:
            pass
    try:
        parsed = plistlib.loads(data)
    except Exception:
        return extract_streamtyped_text(data)

    strings: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, str):
            stripped = value.strip("\x00\r\n\t ")
            if not stripped:
                return
            if stripped.startswith("$") or stripped.startswith("NS"):
                return
            if stripped in {"NSString", "NSObject", "NSDictionary", "NSArray", "NSNumber"}:
                return
            if "IMMessage" in stripped or "AttributeName" in stripped:
                return
            strings.append(stripped)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    walk(parsed)
    if not strings:
        return None
    deduped = list(dict.fromkeys(strings))
    humanish = [
        item
        for item in deduped
        if len(item) > 1 and (any(ch.isspace() for ch in item) or any(ch.isalnum() for ch in item))
    ]
    candidates = humanish or deduped
    if candidates:
        return max(candidates, key=len)
    return extract_streamtyped_text(data)


def decode_typedstream_length(blob: bytes, offset: int) -> tuple[int, int] | None:
    if offset >= len(blob):
        return None
    marker = blob[offset]
    if marker <= 0x7F:
        return marker, offset + 1

    byte_widths = {0x81: 2, 0x82: 4, 0x83: 8}
    width = byte_widths.get(marker)
    if width is None or offset + 1 + width > len(blob):
        return None
    length = int.from_bytes(blob[offset + 1 : offset + 1 + width], "little")
    return length, offset + 1 + width


def extract_typedstream_attribute_string(blob: bytes | None, attribute: str) -> str | None:
    if not blob:
        return None
    data = bytes(blob)
    if data.startswith(b"\x1f\x8b"):
        try:
            data = gzip.decompress(data)
        except OSError:
            pass

    key = attribute.encode("utf-8")
    search_from = 0
    while True:
        key_at = data.find(key, search_from)
        if key_at < 0:
            return None
        value_area = key_at + len(key)
        for length_at in range(value_area, min(value_area + 24, len(data))):
            decoded_length = decode_typedstream_length(data, length_at)
            if decoded_length is None:
                continue
            byte_length, text_start = decoded_length
            text_end = text_start + byte_length
            if byte_length <= 0 or text_end > len(data):
                continue
            try:
                value = data[text_start:text_end].decode("utf-8")
            except UnicodeDecodeError:
                continue
            value = value.strip("\x00\r\n\t ")
            if value and all(char.isprintable() or char.isspace() for char in value):
                return value
        search_from = value_area


def extract_audio_transcription(blob: bytes | None) -> str | None:
    return extract_typedstream_attribute_string(blob, "IMAudioTranscription")


def extract_typedstream_nsstring(blob: bytes) -> str | None:
    marker = b"NSString\x01"
    search_end = len(blob)
    while True:
        marker_at = blob.rfind(marker, 0, search_end)
        if marker_at < 0:
            return None
        payload_start = marker_at + len(marker)
        length_marker = blob.find(b"+", payload_start, min(payload_start + 12, len(blob)))
        if length_marker >= 0:
            decoded_length = decode_typedstream_length(blob, length_marker + 1)
            if decoded_length is not None:
                byte_length, text_start = decoded_length
                text_end = text_start + byte_length
                if byte_length >= 0 and text_end <= len(blob):
                    try:
                        return blob[text_start:text_end].decode("utf-8")
                    except UnicodeDecodeError:
                        pass
        search_end = marker_at


def extract_streamtyped_text(blob: bytes) -> str | None:
    structured_text = extract_typedstream_nsstring(blob)
    if structured_text is not None:
        return structured_text

    decoded = blob.decode("utf-8", errors="ignore")
    reaction_match = re.search(r"reagerade med\s+(.{1,16}?)\s+på(?:\s+[”\"]|\s+en bild)", decoded, re.IGNORECASE)
    if reaction_match:
        return "reagerade med " + reaction_match.group(1).strip() + " på"

    raw_candidates = re.findall(r"[\wåäöÅÄÖéÉ!?.:,;()'’/+\\\-❤️😍🥰😉🙂🙁😄😛😕😐😢 ]{3,}", decoded)
    cleaned: list[str] = []
    for candidate in raw_candidates:
        text = candidate.strip().strip("\x00")
        if not text:
            continue
        if text in {
            "streamtyped",
            "NSAttributedString",
            "NSMutableAttributedString",
            "NSMutableString",
            "NSObject",
            "NSString",
            "NSDictionary",
            "NSNumber",
            "NSValue",
        }:
            continue
        if any(marker in text for marker in ("NSObject", "NSValue", "classesW", "TDate/")):
            continue
        if text.startswith("__kIM") or "AttributeName" in text:
            continue
        if re.fullmatch(r"[0-9A-Fa-f-]{20,}", text):
            continue
        if re.search(r"[a-zåäöA-ZÅÄÖ]{2,}", text) is None and not any(char in text for char in "❤️😍🥰😉🙂🙁😄😛😕😐😢"):
            continue
        text = re.sub(r"^[+][,)!?(]+", "", text).strip()
        text = re.sub(r"^[0-9+\-_/\\]+(?=[A-Za-zÅÄÖåäö])", "", text).strip()
        text = re.sub(r"^[a-z](?=[A-ZÅÄÖ])", "", text).strip()
        text = re.sub(r"^[A-Z](?=[A-ZÅÄÖ][a-zåäö])", "", text).strip()
        text = re.sub(r"^[A-Z](?=reagerade med\b)", "", text).strip()
        cleaned.append(text)
    if not cleaned:
        return None
    return max(cleaned, key=len)


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    text = value.replace("￼", "").strip()
    text = re.sub(r"\s+", " ", text)
    for pattern, replacement in SMILEY_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def decompress_blob(blob: bytes | None) -> bytes | None:
    if not blob:
        return None
    data = bytes(blob)
    if data.startswith(b"\x1f\x8b"):
        try:
            data = gzip.decompress(data)
        except OSError:
            return data
    return data


def parse_message_summary_info(blob: bytes | None) -> dict[str, object] | None:
    """Decode Apple's edit/unsend record stored in message.message_summary_info.

    Retracted (unsent) messages carry a list of removed part indices under "rp".
    Edited messages carry an edit chain per part under "ec"; each entry holds a
    typedstream copy of that version in "t". Returns None when neither is present.
    """
    data = decompress_blob(blob)
    if not data:
        return None
    try:
        parsed = plistlib.loads(data)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None

    result: dict[str, object] = {}
    retracted = parsed.get("rp")
    if isinstance(retracted, (list, tuple)) and len(retracted) > 0:
        result["unsent"] = True

    edit_chain = parsed.get("ec")
    versions: list[str] = []
    if isinstance(edit_chain, dict):
        for entries in edit_chain.values():
            if not isinstance(entries, (list, tuple)):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                text = entry.get("t")
                if isinstance(text, (bytes, bytearray)):
                    decoded = normalize_text(extract_attributed_text(bytes(text)))
                    if decoded:
                        versions.append(decoded)
    if versions:
        deduped = list(dict.fromkeys(versions))
        result["edit_versions"] = deduped
    return result or None


def parse_balloon_payload(blob: bytes | None) -> dict[str, object] | None:
    """Best-effort read of a rich-link/app balloon payload (NSKeyedArchiver plist)."""
    data = decompress_blob(blob)
    if not data:
        return None
    try:
        parsed = plistlib.loads(data)
    except Exception:
        return None

    strings: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    walk(parsed)
    url = next((item for item in strings if item.startswith(("http://", "https://"))), None)
    if not url:
        # No link means this is some other balloon (Find My, Apple Pay, a poll).
        # Its payload keys are not a title, so emit nothing rather than guessing.
        return None

    titles = [item.strip() for item in strings if is_link_title(item)]
    payload: dict[str, object] = {"url": url}
    if titles:
        payload["title"] = max(titles, key=len)
    return payload


def is_link_title(value: str) -> bool:
    """Reject archiver internals that would otherwise win the title on length alone.

    Real preview titles read like prose. The things that beat them in observed
    payloads are single CamelCase tokens (NSKeyedArchiver,
    RichLinkImageAttachmentSubstitute), MIME types (image/vnd.microsoft.icon) and
    query fragments (?FindMyMessagePayloadVersionKey=v0). The discriminator that
    separates all of them from prose is: no spaces plus multiple capital humps.
    """
    text = value.strip()
    if not (4 <= len(text) <= 300) or not any(char.isalpha() for char in text):
        return False
    if text.startswith(("$", "?", "http://", "https://")):
        return False
    if re.match(r"^NS[A-Z]", text):
        return False
    if re.fullmatch(r"[\w.+-]+/[\w.+-]+", text):
        return False
    if re.search(r"RichLink|PayloadVersion|AttachmentSubstitute|MessagePayload|Key$", text):
        return False
    if " " not in text and len(re.findall(r"[A-Z]", text[1:])) >= 2:
        return False
    return True


def normalize_expressive(style_id: str | None) -> str | None:
    if not style_id:
        return None
    raw = str(style_id)
    for prefix in ("com.apple.MobileSMS.expressivesend.", "com.apple.messages.effect.CK"):
        if raw.startswith(prefix):
            name = raw[len(prefix) :]
            if name.endswith("Effect"):
                name = name[: -len("Effect")]
            return name.lower()
    return raw.rsplit(".", 1)[-1].lower() or None


def normalize_balloon(bundle_id: str | None) -> str | None:
    if not bundle_id:
        return None
    raw = str(bundle_id)
    if raw in BALLOON_APPS:
        return BALLOON_APPS[raw]
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw.rsplit(".", 1)[-1].lower() or None


def list_chats(
    conn: sqlite3.Connection,
    query: str | None,
    limit: int | None,
    chat_ids: list[int] | None = None,
) -> list[dict[str, object]]:
    clauses: list[str] = []
    params: list[object] = []
    if chat_ids:
        placeholders = ",".join("?" for _ in chat_ids)
        clauses.append(f"c.ROWID IN ({placeholders})")
        params.extend(int(item) for item in chat_ids)
    if query:
        needle = f"%{query.lower()}%"
        normalized_phone = normalize_phone(query)
        handle_match = "EXISTS (SELECT 1 FROM chat_handle_join mchj JOIN handle mh ON mh.ROWID = mchj.handle_id WHERE mchj.chat_id = c.ROWID AND lower(coalesce(mh.id, '')) LIKE ?)"
        clauses.append(
            "(lower(coalesce(c.display_name, '')) LIKE ? "
            "OR lower(coalesce(c.chat_identifier, '')) LIKE ? "
            f"OR {handle_match})"
        )
        params.extend([needle, needle, needle])
        if len(normalized_phone) >= 7:
            phone_expr = (
                "EXISTS (SELECT 1 FROM chat_handle_join pchj JOIN handle ph ON ph.ROWID = pchj.handle_id "
                "WHERE pchj.chat_id = c.ROWID AND "
                "replace(replace(replace(replace(replace(coalesce(ph.id, ''), ' ', ''), '-', ''), "
                "'(', ''), ')', ''), '+', '') LIKE ?)"
            )
            chat_phone_expr = (
                "replace(replace(replace(replace(replace(coalesce(c.chat_identifier, ''), ' ', ''), '-', ''), "
                "'(', ''), ')', ''), '+', '')"
            )
            phone_tail = normalized_phone[-min(10, len(normalized_phone)) :]
            clauses[-1] = f"({clauses[-1]} OR {phone_expr} OR {chat_phone_expr} LIKE ?)"
            params.extend([f"%{phone_tail}", f"%{phone_tail}"])

    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    limit_clause = ""
    if limit is not None and limit > 0:
        limit_clause = "LIMIT ?"
        params.append(limit)
    sql = f"""
        SELECT
            c.ROWID AS chat_id,
            c.guid AS guid,
            c.display_name AS display_name,
            c.chat_identifier AS chat_identifier,
            c.service_name AS service_name,
            MAX(COALESCE(m.date, cmj.message_date)) AS last_date,
            COUNT(DISTINCT cmj.message_id) AS message_count,
            GROUP_CONCAT(DISTINCT h.id) AS handles
        FROM chat c
        LEFT JOIN chat_handle_join chj ON chj.chat_id = c.ROWID
        LEFT JOIN handle h ON h.ROWID = chj.handle_id
        LEFT JOIN chat_message_join cmj ON cmj.chat_id = c.ROWID
        LEFT JOIN message m ON m.ROWID = cmj.message_id
        {where}
        GROUP BY c.ROWID
        HAVING COUNT(DISTINCT cmj.message_id) > 0
        ORDER BY last_date DESC, c.ROWID DESC
        {limit_clause}
    """
    return [chat_from_row(row) for row in conn.execute(sql, params)]


def chat_from_row(row: sqlite3.Row) -> dict[str, object]:
    handles = [item for item in (row["handles"] or "").split(",") if item]
    title = row["display_name"] or row["chat_identifier"] or ", ".join(handles) or f"chat {row['chat_id']}"
    return {
        "chat_id": row["chat_id"],
        "guid": row["guid"],
        "title": title,
        "display_name": row["display_name"],
        "chat_identifier": row["chat_identifier"],
        "service_name": row["service_name"],
        "last_date": iso_local(row["last_date"]),
        "message_count": row["message_count"],
        "handles": handles,
    }


def lookup_contacts(query: str) -> list[dict[str, object]]:
    script = Path(__file__).with_name("contacts_lookup.swift")
    swift = shutil.which("swift")
    xcrun = shutil.which("xcrun")
    if swift:
        cmd = [swift, str(script), query]
    elif xcrun:
        cmd = [xcrun, "swift", str(script), query]
    else:
        return []
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=30, check=False)
    except Exception:
        return []
    if not proc.stdout.strip():
        return []
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if not payload.get("ok"):
        return []
    contacts = payload.get("contacts")
    return contacts if isinstance(contacts, list) else []


def identifiers_from_contacts(contacts: list[dict[str, object]]) -> list[str]:
    values: list[str] = []
    for contact in contacts:
        for key in ("phones", "emails"):
            entries = contact.get(key)
            if isinstance(entries, list):
                values.extend(str(item) for item in entries if item)
    return list(dict.fromkeys(values))


def chat_matches_identifiers(chat: dict[str, object], identifiers: list[str]) -> bool:
    handles = [str(item) for item in chat.get("handles", [])]
    if chat.get("chat_identifier"):
        handles.append(str(chat["chat_identifier"]))
    comparable_handles = [comparable_identifier(item) for item in handles if item]
    for identifier in identifiers:
        comparable = comparable_identifier(identifier)
        if not comparable:
            continue
        for handle in comparable_handles:
            if not handle:
                continue
            if "@" in comparable and (comparable == handle or comparable in handle or handle in comparable):
                return True
            if comparable.isdigit() and handle.isdigit():
                min_len = min(len(comparable), len(handle))
                if min_len >= 7 and comparable[-min_len:] == handle[-min_len:]:
                    return True
    return False


def unique_chats(chats: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[int] = set()
    unique: list[dict[str, object]] = []
    for chat in chats:
        chat_id = int(chat.get("chat_id") or 0)
        if chat_id in seen:
            continue
        seen.add(chat_id)
        unique.append(chat)
    return unique


def chat_has_messages(chat: dict[str, object]) -> bool:
    return int(chat.get("message_count") or 0) > 0


def chat_is_one_to_one(chat: dict[str, object]) -> bool:
    handles = [str(item) for item in chat.get("handles", []) if item]
    return len(set(handles)) == 1


def find_chats(
    conn: sqlite3.Connection,
    query: str | None,
    limit: int | None,
    resolve_contacts: bool,
) -> tuple[list[dict[str, object]], list[str]]:
    notes: list[str] = []
    if not query:
        return [chat for chat in list_chats(conn, None, limit) if chat_has_messages(chat)], notes

    direct = [chat for chat in list_chats(conn, query, limit) if chat_has_messages(chat)]
    if not resolve_contacts:
        return direct, notes

    contacts = lookup_contacts(query)
    identifiers = identifiers_from_contacts(contacts)
    if not identifiers:
        if not direct:
            notes.append("No macOS Contacts identifiers found; query by phone/email may be required.")
        return direct, notes

    candidates = [chat for chat in list_chats(conn, None, None) if chat_has_messages(chat)]
    matched = [chat for chat in candidates if chat_matches_identifiers(chat, identifiers)]
    combined = unique_chats(direct + matched)
    combined.sort(key=lambda item: str(item.get("last_date") or ""), reverse=True)
    if not combined:
        notes.append("Contacts resolved, but none of those identifiers matched a Messages chat.")
    elif len(combined) > len(direct):
        notes.append("Included additional chats matched through macOS Contacts identifiers.")
    if limit is not None and limit > 0:
        return combined[:limit], notes
    return combined, notes


def get_chat(conn: sqlite3.Connection, chat_id: int) -> dict[str, object] | None:
    rows = list_chats(conn, None, None, chat_ids=[int(chat_id)])
    return rows[0] if rows else None


def datetime_to_apple_ns(value: dt.datetime) -> int:
    return int((value.astimezone(dt.timezone.utc) - APPLE_EPOCH).total_seconds() * 1_000_000_000)


def parse_local_date_bound(value: str | None, end_of_day: bool = False) -> int | None:
    """Convert a local date/datetime to Apple nanoseconds.

    A bare date used as an upper bound covers the whole day: the returned value is
    one nanosecond before the next local midnight, so messages sent in the final
    second of the day are still included.
    """
    if not value:
        return None
    raw = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed_date = dt.date.fromisoformat(raw)
        if end_of_day:
            next_midnight = dt.datetime.combine(parsed_date + dt.timedelta(days=1), dt.time.min).astimezone()
            return datetime_to_apple_ns(next_midnight) - 1
        local_dt = dt.datetime.combine(parsed_date, dt.time.min).astimezone()
        return datetime_to_apple_ns(local_dt)
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return datetime_to_apple_ns(parsed)


def get_messages_between(
    conn: sqlite3.Connection,
    chat_id: int,
    limit: int | None,
    date_from_ns: int | None,
    date_to_ns: int | None,
    me_name: str,
    contact_name: str | None,
    handle_names: dict[str, str] | None = None,
    is_group: bool = False,
) -> list[dict[str, object]]:
    msg_cols = table_columns(conn, "message")
    select_cols = [
        "m.ROWID AS message_id",
        optional_col(msg_cols, "m", "guid"),
        optional_col(msg_cols, "m", "text"),
        optional_col(msg_cols, "m", "attributedBody"),
        optional_col(msg_cols, "m", "date"),
        optional_col(msg_cols, "m", "date_read"),
        optional_col(msg_cols, "m", "date_delivered"),
        optional_col(msg_cols, "m", "date_edited"),
        optional_col(msg_cols, "m", "is_from_me"),
        optional_col(msg_cols, "m", "is_audio_message"),
        optional_col(msg_cols, "m", "service"),
        optional_col(msg_cols, "m", "handle_id"),
        optional_col(msg_cols, "m", "cache_has_attachments"),
        optional_col(msg_cols, "m", "associated_message_guid"),
        optional_col(msg_cols, "m", "associated_message_type"),
        optional_col(msg_cols, "m", "thread_originator_guid"),
        optional_col(msg_cols, "m", "message_summary_info"),
        optional_col(msg_cols, "m", "expressive_send_style_id"),
        optional_col(msg_cols, "m", "balloon_bundle_id"),
        optional_col(msg_cols, "m", "payload_data"),
        "h.id AS handle" if "handle_id" in msg_cols else "NULL AS handle",
        "cmj.message_date AS chat_message_date",
    ]
    handle_join = "LEFT JOIN handle h ON h.ROWID = m.handle_id" if "handle_id" in msg_cols else ""
    where = ["cmj.chat_id = ?"]
    params: list[object] = [chat_id]
    if date_from_ns is not None:
        where.append("COALESCE(m.date, cmj.message_date) >= ?")
        params.append(date_from_ns)
    if date_to_ns is not None:
        where.append("COALESCE(m.date, cmj.message_date) <= ?")
        params.append(date_to_ns)
    limit_clause = ""
    if limit is not None and limit > 0:
        limit_clause = "LIMIT ?"
        params.append(limit)
    sql = f"""
        SELECT {", ".join(select_cols)}
        FROM message m
        JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
        {handle_join}
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(m.date, cmj.message_date) DESC, m.ROWID DESC
        {limit_clause}
    """
    rows = list(conn.execute(sql, params))
    rows.reverse()

    handle_names = handle_names or {}
    messages: list[dict[str, object]] = []
    for row in rows:
        is_audio_message = bool(row["is_audio_message"])
        transcription = extract_audio_transcription(row["attributedBody"]) if is_audio_message else None
        text = transcription or row["text"] or extract_attributed_text(row["attributedBody"])
        normalized = normalize_text(text)
        normalized_transcription = normalize_text(transcription)
        tapback = tapback_payload(row["associated_message_type"], row["associated_message_guid"], normalized)
        if tapback:
            normalized = str(tapback["emoji"])
        is_from_me = bool(row["is_from_me"])
        handle = row["handle"]
        if is_group:
            remote_name = handle_names.get(str(handle)) or handle or contact_name or "Andra"
        else:
            remote_name = contact_name or handle_names.get(str(handle)) or handle or "Andra"
        sender_name = me_name if is_from_me else str(remote_name)

        summary = parse_message_summary_info(row["message_summary_info"])
        sent_at = local_datetime(row["date"] if row["date"] is not None else row["chat_message_date"])
        read_at = local_datetime(row["date_read"])
        delivered_at = local_datetime(row["date_delivered"])
        edited_at = local_datetime(row["date_edited"])

        message = {
            "message_id": row["message_id"],
            "chat_id": chat_id,
            "guid": row["guid"],
            "dt": sent_at,
            "date": sent_at.isoformat(timespec="seconds") if sent_at else None,
            "display_date": display_time(row["date"] if row["date"] is not None else row["chat_message_date"]),
            "sender": sender_name,
            "is_from_me": is_from_me,
            "handle": handle,
            "service": row["service"],
            "message_type": "audio" if is_audio_message else "message",
            "text": normalized,
            "transcription": normalized_transcription or None,
            "tapback": tapback,
            "thread_originator_guid": row["thread_originator_guid"],
            "read_at": read_at,
            "delivered_at": delivered_at,
            "edited_at": edited_at,
            "edit_versions": (summary or {}).get("edit_versions"),
            "unsent": bool((summary or {}).get("unsent")),
            "expressive": normalize_expressive(row["expressive_send_style_id"]),
            "balloon": normalize_balloon(row["balloon_bundle_id"]),
            "balloon_payload": parse_balloon_payload(row["payload_data"]) if row["balloon_bundle_id"] else None,
            "reactions": [],
            "attachments": [],
        }
        messages.append(message)

    attach_by_message = get_attachments(conn, [int(message["message_id"]) for message in messages])
    for message in messages:
        message["attachments"] = attach_by_message.get(int(message["message_id"]), [])
    return messages


def tapback_payload(raw_type: object, target_guid: object, body_text: str = "") -> dict[str, object] | None:
    try:
        tapback_type = int(raw_type)
    except (TypeError, ValueError):
        return None
    if tapback_type == 0:
        return None

    if tapback_type in TAPBACKS:
        name, emoji = TAPBACKS[tapback_type]
    else:
        name = "reaction"
        emoji = extract_reaction_emoji(body_text) or "reaction"

    target = str(target_guid or "")
    return {
        "type": tapback_type,
        "name": name,
        "emoji": emoji,
        "target_guid": target.replace("p:0/", "").replace("bp:0/", ""),
        "removed": tapback_type >= 3000,
    }


def extract_reaction_emoji(text: str) -> str | None:
    if not text:
        return None
    lowered = text.lower()
    if "gav ett hjärta" in lowered or "älskade" in lowered:
        return "❤️"
    if "gillade" in lowered:
        return "👍"
    if "ogillade" in lowered:
        return "👎"
    if "skrattade" in lowered:
        return "😂"
    if "betonade" in lowered:
        return "‼️"
    if "ifrågasatte" in lowered:
        return "❓"

    match = re.search(r"reagerade med\s+(.+?)\s+på\s+[”\"]", text, re.IGNORECASE)
    if not match:
        match = re.search(r"reagerade med\s+(.+?)\s+på$", text, re.IGNORECASE)
    if not match:
        match = re.search(r"reagerade med\s+(.+?)\s+på\s+en bild", text, re.IGNORECASE)
    if not match:
        match = re.search(r"reacted with\s+(.+?)\s+to\s+[”\"]", text, re.IGNORECASE)
    if not match:
        return None
    reaction = match.group(1).strip()
    reaction = reaction.strip("'\"“”")
    return reaction[:16] if reaction else None


def get_attachments(conn: sqlite3.Connection, message_ids: list[int]) -> dict[int, list[dict[str, object]]]:
    if not message_ids:
        return {}
    att_cols = table_columns(conn, "attachment")
    cols = [
        "maj.message_id AS message_id",
        "a.ROWID AS attachment_id",
        optional_col(att_cols, "a", "guid"),
        optional_col(att_cols, "a", "filename"),
        optional_col(att_cols, "a", "mime_type"),
        optional_col(att_cols, "a", "uti"),
        optional_col(att_cols, "a", "transfer_name"),
        optional_col(att_cols, "a", "total_bytes"),
    ]
    placeholders = ",".join("?" for _ in message_ids)
    sql = f"""
        SELECT {", ".join(cols)}
        FROM message_attachment_join maj
        JOIN attachment a ON a.ROWID = maj.attachment_id
        WHERE maj.message_id IN ({placeholders})
        ORDER BY maj.message_id, a.ROWID
    """
    by_message: dict[int, list[dict[str, object]]] = {}
    for row in conn.execute(sql, message_ids):
        path = expand_local_path(row["filename"])
        item = {
            "attachment_id": row["attachment_id"],
            "guid": row["guid"],
            "filename": row["filename"],
            "path": path,
            "transfer_name": row["transfer_name"],
            "mime_type": row["mime_type"],
            "uti": row["uti"],
            "total_bytes": row["total_bytes"],
            "is_image": is_image_attachment(path, row["mime_type"], row["uti"]),
        }
        by_message.setdefault(int(row["message_id"]), []).append(item)
    return by_message


def message_identity(message: dict[str, object]) -> tuple[str, object]:
    guid = str(message.get("guid") or "").strip()
    if guid:
        return "guid", guid
    message_id = message.get("message_id")
    if message_id is not None:
        return "rowid", int(message_id)
    return "content", (
        message.get("date"),
        message.get("is_from_me"),
        message.get("handle"),
        message.get("text"),
    )


def deduplicate_messages(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[tuple[str, object]] = set()
    unique: list[dict[str, object]] = []
    for message in messages:
        identity = message_identity(message)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(message)
    return unique


def fold_reactions(
    messages: list[dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Move tapbacks out of the timeline and onto the message they react to.

    A reaction is an annotation on a turn, not a turn of its own. Removal events
    (associated_message_type 3000-3005) cancel the matching reaction from the same
    sender. Reactions whose target is outside the exported window are returned
    separately so nothing is dropped silently.
    """
    by_guid: dict[str, dict[str, object]] = {}
    for message in messages:
        guid = str(message.get("guid") or "").strip()
        if guid:
            by_guid[guid] = message

    timeline: list[dict[str, object]] = []
    pending: list[tuple[dict[str, object], dict[str, object]]] = []
    orphans: list[dict[str, object]] = []

    for message in messages:
        tapback = message.get("tapback")
        if not tapback:
            timeline.append(message)
            continue
        pending.append((message, dict(tapback)))

    for message, tapback in pending:
        target_guid = str(tapback.get("target_guid") or "")
        target = by_guid.get(target_guid)
        base_type = int(tapback.get("type") or 0)
        removed = bool(tapback.get("removed"))
        emoji = str(tapback.get("emoji") or "")
        if removed and emoji.startswith("removed "):
            emoji = emoji[len("removed ") :]
        entry = {
            "by": message.get("sender"),
            "emoji": emoji,
            "name": tapback.get("name"),
            "dt": message.get("dt"),
            "removed": removed,
            "base_type": base_type - 1000 if removed else base_type,
        }
        if target is None:
            orphans.append(
                {
                    "by": message.get("sender"),
                    "emoji": emoji,
                    "t": compact_time(message.get("dt")),
                    "target_guid": target_guid or None,
                }
            )
            continue
        target.setdefault("reactions", []).append(entry)

    for message in timeline:
        reactions = message.get("reactions") or []
        if not reactions:
            continue
        latest: dict[tuple[str, int], dict[str, object]] = {}
        for entry in sorted(reactions, key=lambda item: item.get("dt") or dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
            key = (str(entry.get("by")), int(entry.get("base_type") or 0))
            latest[key] = entry
        message["reactions"] = [
            {"by": entry["by"], "emoji": entry["emoji"], "t": compact_time(entry.get("dt"))}
            for entry in latest.values()
            if not entry.get("removed")
        ]
    return timeline, orphans


def resolve_threads(messages: list[dict[str, object]]) -> None:
    by_guid = {
        str(message.get("guid")): int(message["message_id"])
        for message in messages
        if message.get("guid")
    }
    for message in messages:
        origin = str(message.get("thread_originator_guid") or "").strip()
        if not origin:
            continue
        origin = origin.replace("p:0/", "").replace("bp:0/", "")
        target = by_guid.get(origin)
        if target is not None and target != int(message["message_id"]):
            message["reply_to"] = target


def compute_timing(messages: list[dict[str, object]]) -> None:
    """Annotate turn changes with reply latency and outgoing messages with read latency."""
    previous: dict[str, object] | None = None
    for message in messages:
        current_dt = message.get("dt")
        if previous is not None and isinstance(current_dt, dt.datetime):
            previous_dt = previous.get("dt")
            if (
                isinstance(previous_dt, dt.datetime)
                and previous.get("sender") != message.get("sender")
            ):
                delta = (current_dt - previous_dt).total_seconds()
                if delta >= 0:
                    message["reply_after_s"] = int(round(delta))
        read_at = message.get("read_at")
        if isinstance(read_at, dt.datetime) and isinstance(current_dt, dt.datetime):
            delta = (read_at - current_dt).total_seconds()
            if delta > 0:
                message["read_after_s"] = int(round(delta))
        previous = message


def build_sessions(messages: list[dict[str, object]], gap_hours: float) -> list[dict[str, object]]:
    """Group messages into bursts separated by at least gap_hours of silence."""
    sessions: list[dict[str, object]] = []
    gap = dt.timedelta(hours=gap_hours)
    current: list[dict[str, object]] = []
    previous_end: dt.datetime | None = None

    def close(bucket: list[dict[str, object]], gap_before: dt.timedelta | None) -> None:
        if not bucket:
            return
        start = bucket[0].get("dt")
        end = bucket[-1].get("dt")
        counts: dict[str, int] = {}
        for item in bucket:
            sender = str(item.get("sender"))
            counts[sender] = counts.get(sender, 0) + 1
        session = {
            "n": len(sessions) + 1,
            "start": compact_time(start),
            "end": compact_time(end),
            "ids": [int(bucket[0]["message_id"]), int(bucket[-1]["message_id"])],
            "count": len(bucket),
            "by_sender": counts,
            "opened_by": bucket[0].get("sender"),
            "closed_by": bucket[-1].get("sender"),
        }
        if gap_before is not None:
            session["gap_before_h"] = round(gap_before.total_seconds() / 3600, 1)
        if isinstance(start, dt.datetime) and isinstance(end, dt.datetime):
            session["duration_min"] = round((end - start).total_seconds() / 60, 1)
        sessions.append(session)

    gap_before: dt.timedelta | None = None
    for message in messages:
        when = message.get("dt")
        if not isinstance(when, dt.datetime):
            continue
        if previous_end is not None and when - previous_end >= gap:
            close(current, gap_before)
            gap_before = when - previous_end
            current = []
        current.append(message)
        previous_end = when
    close(current, gap_before)
    return sessions


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def build_stats(
    messages: list[dict[str, object]],
    sessions: list[dict[str, object]],
    orphan_reactions: list[dict[str, object]],
    silence_days: int,
    session_gap_hours: float = DEFAULT_SESSION_GAP_HOURS,
) -> dict[str, object]:
    senders = list(dict.fromkeys(str(message.get("sender")) for message in messages))
    totals = {sender: 0 for sender in senders}
    words = {sender: 0 for sender in senders}
    chars = {sender: 0 for sender in senders}
    reply_latency: dict[str, list[float]] = {sender: [] for sender in senders}
    read_latency: dict[str, list[float]] = {sender: [] for sender in senders}
    reactions_given: dict[str, dict[str, int]] = {}
    by_month: dict[str, dict[str, int]] = {}
    by_hour: dict[str, dict[str, int]] = {}
    by_weekday: dict[str, dict[str, int]] = {}
    # A gap that spans a session boundary is a silence, not a slow reply. Counting it
    # would let one overnight gap dominate the median.
    session_gap_cap = session_gap_hours * 3600
    attachment_status = {
        "images": 0,
        "vision_ok": 0,
        "vision_failed": 0,
        "file_missing": 0,
        "no_local_path": 0,
        "vision_not_run": 0,
        "text_extracted": 0,
    }
    attachments = 0
    reaction_count = 0
    voice = 0
    voice_transcribed = 0
    edited = 0
    unsent = 0
    threaded = 0

    for message in messages:
        sender = str(message.get("sender"))
        totals[sender] = totals.get(sender, 0) + 1
        text = str(message.get("text") or "")
        words[sender] = words.get(sender, 0) + len(text.split())
        chars[sender] = chars.get(sender, 0) + len(text)
        for attachment in message.get("attachments") or []:
            if not isinstance(attachment, dict):
                continue
            attachments += 1
            if attachment.get("is_image"):
                attachment_status["images"] += 1
                vision = attachment.get("vision")
                if not attachment.get("path"):
                    # attachment.filename is NULL: Messages never stored a local file.
                    attachment_status["no_local_path"] += 1
                elif isinstance(vision, dict) and vision.get("ok"):
                    attachment_status["vision_ok"] += 1
                elif isinstance(vision, dict) and "not found" in str(vision.get("error", "")):
                    attachment_status["file_missing"] += 1
                elif vision is not None:
                    attachment_status["vision_failed"] += 1
                else:
                    attachment_status["vision_not_run"] += 1
            elif attachment.get("text"):
                attachment_status["text_extracted"] += 1
        for reaction in message.get("reactions") or []:
            reaction_count += 1
            actor = str(reaction.get("by"))
            emoji = str(reaction.get("emoji"))
            reactions_given.setdefault(actor, {})
            reactions_given[actor][emoji] = reactions_given[actor].get(emoji, 0) + 1
        if message.get("message_type") == "audio":
            voice += 1
            if message.get("transcription"):
                voice_transcribed += 1
        if message.get("edit_versions"):
            edited += 1
        if message.get("unsent"):
            unsent += 1
        if message.get("reply_to"):
            threaded += 1
        if isinstance(message.get("reply_after_s"), int) and message["reply_after_s"] < session_gap_cap:
            reply_latency.setdefault(sender, []).append(float(message["reply_after_s"]))
        if isinstance(message.get("read_after_s"), int):
            read_latency.setdefault(sender, []).append(float(message["read_after_s"]))
        when = message.get("dt")
        if isinstance(when, dt.datetime):
            month = when.strftime("%Y-%m")
            by_month.setdefault(month, {})
            by_month[month][sender] = by_month[month].get(sender, 0) + 1
            hour = when.strftime("%H")
            by_hour.setdefault(hour, {})
            by_hour[hour][sender] = by_hour[hour].get(sender, 0) + 1
            weekday = when.strftime("%a")
            by_weekday.setdefault(weekday, {})
            by_weekday[weekday][sender] = by_weekday[weekday].get(sender, 0) + 1

    silences: list[dict[str, object]] = []
    threshold = dt.timedelta(days=silence_days)
    previous: dict[str, object] | None = None
    for message in messages:
        when = message.get("dt")
        if previous is not None and isinstance(when, dt.datetime):
            previous_dt = previous.get("dt")
            if isinstance(previous_dt, dt.datetime) and when - previous_dt >= threshold:
                silences.append(
                    {
                        "from": compact_time(previous_dt),
                        "to": compact_time(when),
                        "days": round((when - previous_dt).total_seconds() / 86400, 1),
                        "last_before": previous.get("sender"),
                        "first_after": message.get("sender"),
                    }
                )
        previous = message

    first_dt = next((m.get("dt") for m in messages if isinstance(m.get("dt"), dt.datetime)), None)
    last_dt = next((m.get("dt") for m in reversed(messages) if isinstance(m.get("dt"), dt.datetime)), None)

    def latency_summary(pool: dict[str, list[float]]) -> dict[str, object]:
        summary: dict[str, object] = {}
        for sender, values in pool.items():
            if not values:
                continue
            summary[sender] = {
                "n": len(values),
                "median_s": int(statistics.median(values)),
                "p90_s": int(percentile(values, 0.9) or 0),
            }
        return summary

    opened_by: dict[str, int] = {}
    closed_by: dict[str, int] = {}
    for session in sessions:
        opened_by[str(session.get("opened_by"))] = opened_by.get(str(session.get("opened_by")), 0) + 1
        closed_by[str(session.get("closed_by"))] = closed_by.get(str(session.get("closed_by")), 0) + 1

    stats: dict[str, object] = {
        "span": {
            "first": compact_time(first_dt),
            "last": compact_time(last_dt),
            "days": round((last_dt - first_dt).total_seconds() / 86400, 1) if first_dt and last_dt else None,
        },
        "totals": {
            "messages": len(messages),
            "by_sender": totals,
            "attachments": attachments,
            "reactions": reaction_count,
            "orphan_reactions": len(orphan_reactions),
            "voice_messages": voice,
            "voice_transcribed": voice_transcribed,
            "edited": edited,
            "unsent": unsent,
            "threaded_replies": threaded,
        },
        "attachment_coverage": dict(
            attachment_status,
            note=(
                "The five image buckets sum to images. file_missing (iCloud-offloaded or deleted) "
                "and no_local_path (Messages stored no file) are normal, not export errors; "
                "vision_failed is a real problem."
            ),
        ),
        "words_by_sender": words,
        "avg_chars_by_sender": {
            sender: round(chars[sender] / totals[sender], 1) for sender in totals if totals[sender]
        },
        "reply_latency": {
            "note": (
                f"Seconds to answer the other person, counted only for gaps under the "
                f"{session_gap_hours}h session threshold; longer gaps are listed as silences."
            ),
            "by_sender": latency_summary(reply_latency),
        },
        "read_latency": {
            "note": "Seconds between sending and the recipient reading it, where Messages recorded a read receipt.",
            "by_sender": latency_summary(read_latency),
        },
        "sessions": {
            "count": len(sessions),
            "median_messages": int(statistics.median([s["count"] for s in sessions])) if sessions else None,
            "opened_by": opened_by,
            "closed_by": closed_by,
        },
        "silences": silences,
        "reactions_given": reactions_given,
        "by_month": by_month,
        "by_weekday": by_weekday,
        "by_hour": by_hour,
    }
    return stats


def is_image_attachment(path: str | None, mime_type: str | None, uti: str | None) -> bool:
    if mime_type and str(mime_type).lower().startswith("image/"):
        return True
    if uti and "image" in str(uti).lower():
        return True
    if path and Path(path).suffix.lower() in IMAGE_EXTENSIONS:
        return True
    return False


def swift_command(script_name: str) -> list[str] | None:
    script = Path(__file__).with_name(script_name)
    swift = shutil.which("swift")
    xcrun = shutil.which("xcrun")
    if swift:
        return [swift, str(script)]
    if xcrun:
        return [xcrun, "swift", str(script)]
    return None


def run_swift_chunk(script_name: str, cmd: list[str], paths: list[str], timeout: int) -> dict[str, dict[str, object]]:
    try:
        proc = subprocess.run(
            cmd + ["--stdin"],
            input="\n".join(paths),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {path: {"ok": False, "error": f"{script_name} timed out."} for path in paths}
    except Exception as exc:
        return {path: {"ok": False, "error": str(exc)} for path in paths}

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"{script_name} produced no JSON"
        return {path: {"ok": False, "error": detail} for path in paths}

    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        results = [payload] if isinstance(payload, dict) else []
    by_path: dict[str, dict[str, object]] = {}
    for index, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        key = str(item.get("path") or (paths[index] if index < len(paths) else ""))
        by_path[key] = item
    return by_path


def run_swift_batch(
    script_name: str,
    paths: list[str],
    timeout_per_item: int = SWIFT_TIMEOUT_PER_ITEM,
    chunk_size: int = SWIFT_CHUNK_SIZE,
) -> dict[str, dict[str, object]]:
    """Run a Swift helper over many paths, a chunk of files per process.

    Interpreting a Swift script costs about half a second of startup, so one
    process per file wastes minutes on a large export. One process for everything
    is worse in a different way: a single slow file can time the batch out and
    discard every result with it. Chunking keeps the startup saving while capping
    what one timeout can cost.
    """
    if not paths:
        return {}
    cmd = swift_command(script_name)
    if cmd is None:
        error = {"ok": False, "error": "Swift command not found; install Apple Command Line Tools."}
        return {path: dict(error) for path in paths}

    by_path: dict[str, dict[str, object]] = {}
    for start in range(0, len(paths), chunk_size):
        chunk = paths[start : start + chunk_size]
        timeout = max(60, timeout_per_item * len(chunk))
        by_path.update(run_swift_chunk(script_name, cmd, chunk, timeout))
    for path in paths:
        by_path.setdefault(path, {"ok": False, "error": f"{script_name} returned no result."})
    return by_path


def add_vision_descriptions(messages: list[dict[str, object]]) -> None:
    targets: list[str] = []
    for message in messages:
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict):
                continue
            path = attachment.get("path")
            if attachment.get("is_image") and isinstance(path, str):
                if os.path.exists(path):
                    targets.append(path)
                else:
                    attachment["vision"] = {"ok": False, "error": f"File not found: {path}"}
    if not targets:
        return
    results = run_swift_batch("vision_describe.swift", list(dict.fromkeys(targets)))
    for message in messages:
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict) or "vision" in attachment:
                continue
            path = attachment.get("path")
            if attachment.get("is_image") and isinstance(path, str):
                attachment["vision"] = results.get(path)


def is_document_attachment(path: str | None, mime_type: str | None, uti: str | None) -> bool:
    blob = f"{mime_type or ''} {uti or ''}".lower()
    if "pdf" in blob or "vcard" in blob or "wordprocessingml" in blob:
        return True
    if blob.startswith("text/") or "text/" in blob:
        return True
    if path and Path(path).suffix.lower() in DOCUMENT_TEXT_EXTENSIONS:
        return True
    return False


def read_docx_text(path: str, limit: int) -> str | None:
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
    except Exception:
        return None
    parts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", xml, re.DOTALL)
    text = " ".join(re.sub(r"<[^>]+>", "", part) for part in parts)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] if text else None


def read_plain_text(path: str, limit: int) -> str | None:
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None
    text = re.sub(r"\s+", " ", raw).strip()
    return text[:limit] if text else None


def add_document_text(messages: list[dict[str, object]], limit: int) -> None:
    """Pull readable text out of PDF/DOCX/text attachments so they are not opaque."""
    pdf_targets: list[str] = []
    for message in messages:
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict):
                continue
            path = attachment.get("path")
            if not isinstance(path, str) or attachment.get("is_image"):
                continue
            if not is_document_attachment(path, attachment.get("mime_type"), attachment.get("uti")):
                continue
            if not os.path.exists(path):
                continue
            suffix = Path(path).suffix.lower()
            blob = f"{attachment.get('mime_type') or ''} {attachment.get('uti') or ''}".lower()
            if suffix == ".pdf" or "pdf" in blob:
                pdf_targets.append(path)
            elif suffix == ".docx" or "wordprocessingml" in blob:
                text = read_docx_text(path, limit)
                if text:
                    attachment["text"] = text
            else:
                text = read_plain_text(path, limit)
                if text:
                    attachment["text"] = text

    if not pdf_targets:
        return
    results = run_swift_batch("doc_text.swift", list(dict.fromkeys(pdf_targets)))
    for message in messages:
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict) or "text" in attachment:
                continue
            path = attachment.get("path")
            if not isinstance(path, str):
                continue
            payload = results.get(path)
            if not isinstance(payload, dict) or not payload.get("ok"):
                continue
            text = str(payload.get("text") or "").strip()
            if text:
                attachment["text"] = text[:limit]
                if payload.get("pages"):
                    attachment["pages"] = payload["pages"]


def effective_attachment_mode(mode: str, describe_images: bool) -> str:
    if not describe_images:
        return mode
    if mode == "extract":
        return "both"
    if mode == "none":
        return "vision"
    return mode


def safe_attachment_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9ÅÄÖåäö._-]+", "-", value.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-.")
    return cleaned or "attachment"


def extract_attachments(
    messages: list[dict[str, object]],
    destination_dir: str,
    contact_name: str,
    relative_to: str | None = None,
) -> None:
    root = Path(expand_local_path(destination_dir) or destination_dir).resolve()
    contact_dir = root / safe_filename_part(contact_name)
    base = Path(expand_local_path(relative_to) or relative_to).resolve() if relative_to else None
    for message in messages:
        message_id = int(message.get("message_id") or 0)
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict):
                continue
            source_value = attachment.get("path")
            if not isinstance(source_value, str) or not source_value:
                attachment["extraction_error"] = "Attachment has no local source path."
                continue
            source = Path(source_value)
            if not source.exists():
                attachment["extraction_error"] = f"File not found: {source}"
                continue
            display_name = str(attachment.get("transfer_name") or source.name or "attachment")
            attachment_id = int(attachment.get("attachment_id") or 0)
            target_dir = contact_dir / str(message_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f"{attachment_id}-{safe_attachment_filename(display_name)}"
            try:
                shutil.copy2(source, target)
                attachment["exported_path"] = str(target)
                if base is not None:
                    try:
                        attachment["exported_rel"] = os.path.relpath(target, base)
                    except ValueError:
                        pass
            except OSError as exc:
                attachment["extraction_error"] = str(exc)


def compact_vision(payload: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(payload, dict):
        return None
    if not payload.get("ok"):
        error = payload.get("error")
        return {"error": str(error)} if error else None
    compact: dict[str, object] = {}
    labels = payload.get("labels")
    if isinstance(labels, list):
        names = [str(item.get("label")) for item in labels[:4] if isinstance(item, dict) and item.get("label")]
        if names:
            compact["labels"] = names
    texts = payload.get("texts")
    if isinstance(texts, list):
        snippets = [str(item.get("text")) for item in texts[:6] if isinstance(item, dict) and item.get("text")]
        if snippets:
            compact["ocr"] = snippets
    face_count = payload.get("face_count")
    if isinstance(face_count, int) and face_count > 0:
        compact["faces"] = face_count
    return compact or None


def compact_attachment(attachment: dict[str, object], redact: bool) -> dict[str, object]:
    item: dict[str, object] = {}
    name = attachment.get("transfer_name") or attachment.get("filename")
    if name:
        item["name"] = Path(str(name)).name
    kind = attachment.get("mime_type") or attachment.get("uti")
    if kind:
        item["type"] = str(kind)
    if attachment.get("is_image"):
        item["image"] = True
    size = attachment.get("total_bytes")
    if isinstance(size, int) and size > 0:
        item["bytes"] = size
    vision = compact_vision(attachment.get("vision"))
    if vision:
        item["vision"] = vision
    text = attachment.get("text")
    if text:
        item["text"] = redact_text(str(text)) if redact else str(text)
    if attachment.get("pages"):
        item["pages"] = attachment["pages"]
    rel = attachment.get("exported_rel") or attachment.get("exported_path")
    if rel:
        item["file"] = str(rel)
    if attachment.get("extraction_error"):
        item["error"] = str(attachment["extraction_error"])
    return item


def compact_message(
    message: dict[str, object],
    include_guids: bool,
    redact: bool,
    default_service: str | None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "id": int(message["message_id"]),
        "t": compact_time(message.get("dt")),
        "s": message.get("sender"),
    }
    if include_guids and message.get("guid"):
        item["guid"] = message["guid"]
    text = message.get("text")
    if text:
        item["text"] = redact_text(str(text)) if redact else str(text)
    if message.get("message_type") == "audio":
        item["kind"] = "voice"
        if message.get("transcription"):
            item["transcript"] = "apple"
        else:
            item["transcript"] = None
    if message.get("reply_to"):
        item["reply_to"] = message["reply_to"]
    if isinstance(message.get("reply_after_s"), int):
        item["reply_after_s"] = message["reply_after_s"]
    if isinstance(message.get("read_after_s"), int):
        item["read_after_s"] = message["read_after_s"]
    reactions = message.get("reactions") or []
    if reactions:
        item["reactions"] = [
            {"by": entry.get("by"), "emoji": entry.get("emoji")} for entry in reactions
        ]
    if message.get("unsent"):
        item["unsent"] = True
    versions = message.get("edit_versions")
    if versions:
        previous = [
            redact_text(str(value)) if redact else str(value)
            for value in versions
            if str(value) != str(text)
        ]
        item["edited"] = {"versions": len(versions)}
        if previous:
            item["edited"]["previous"] = previous
    if message.get("expressive"):
        item["effect"] = message["expressive"]
    if message.get("balloon"):
        item["app"] = message["balloon"]
        payload = message.get("balloon_payload")
        if isinstance(payload, dict) and payload:
            item["link"] = payload
    service = message.get("service")
    if service and service != default_service:
        item["service"] = service
    attachments = message.get("attachments") or []
    if attachments:
        item["att"] = [compact_attachment(entry, redact) for entry in attachments if isinstance(entry, dict)]
    return item


def build_field_legend() -> dict[str, str]:
    return {
        "id": "message ROWID in chat.db; stable on this Mac and usable to merge overlapping exports",
        "t": "local send time, YYYY-MM-DD HH:MM:SS, in the timezone named in export.timezone",
        "s": "sender name; see participants",
        "text": "decoded message text; voice messages carry Apple's own transcription here",
        "kind": "voice for native Messages voice notes; absent for ordinary messages",
        "transcript": "apple when Apple stored a transcription, null when the voice note has none",
        "reply_to": "id of the message this is an inline reply to",
        "reply_after_s": "seconds since the other person's previous message (present only on turn changes)",
        "read_after_s": "seconds between sending and the recipient reading it",
        "reactions": "tapbacks placed ON this message: [{by, emoji}]. Reactions are not separate messages.",
        "unsent": "true when the sender retracted the message; Messages usually clears the text too",
        "edited": "{versions, previous[]} when the message was edited after sending",
        "effect": "send effect such as impact, loud, invisibleink, confetti",
        "app": "app/balloon type such as link, apple-pay, handwriting",
        "link": "{url, title} preview for link balloons",
        "service": "only present when it differs from export.default_service",
        "att": "attachments: [{name, type, image, bytes, vision:{labels,ocr,faces}, text, file}]",
        "_omitted": "Every field above is omitted when empty, false or unknown. Absent means none.",
    }


def build_readme() -> str:
    return (
        "Compact export of one macOS Messages conversation, read-only from chat.db. "
        "This file is JSON even when the name ends in -json.txt. "
        "Empty fields are omitted rather than written as null, so a message is usually just id/t/s/text. "
        "Tapbacks are folded into the reactions field of the message they target instead of appearing as "
        "separate messages. stats and sessions are derived from messages and need no recomputation."
    )


def build_compact_payload(
    db_path: str | None,
    chat: dict[str, object],
    chats: list[dict[str, object]],
    messages: list[dict[str, object]],
    sessions: list[dict[str, object]],
    stats: dict[str, object] | None,
    orphan_reactions: list[dict[str, object]],
    notes: list[str],
    me_name: str,
    contact_name: str,
    date_from: str | None,
    date_to: str | None,
    attachment_mode: str,
    attachments_dir: str | None,
    include_guids: bool,
    redact: bool,
) -> dict[str, object]:
    services = [str(message.get("service")) for message in messages if message.get("service")]
    default_service = max(set(services), key=services.count) if services else None
    handles = [str(item) for item in chat.get("handles", [])]
    if redact:
        handles = [redact_identifier(item) or "" for item in handles]

    payload: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "readme": build_readme(),
        "fields": build_field_legend(),
        "export": {
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": db_path,
            "date_from": date_from,
            "date_to": date_to,
            "timezone": dt.datetime.now().astimezone().strftime("%z"),
            "default_service": default_service,
            "attachment_mode": attachment_mode,
            "attachments_dir": attachments_dir,
            "redacted": redact,
        },
        "participants": {
            me_name: {"role": "me"},
            contact_name: {"role": "contact", "handles": handles},
        },
        "chat": {
            "title": chat.get("title"),
            "chat_ids": [int(item["chat_id"]) for item in chats],
            "service": chat.get("service_name"),
        },
    }
    if stats is not None:
        payload["stats"] = stats
    if sessions:
        payload["sessions"] = sessions
    payload["messages"] = [
        compact_message(message, include_guids, redact, default_service) for message in messages
    ]
    if orphan_reactions:
        payload["orphan_reactions"] = orphan_reactions
        notes = notes + [
            f"{len(orphan_reactions)} reactions target messages outside the exported window; "
            "they are listed under orphan_reactions."
        ]
    if notes:
        payload["notes"] = notes
    return payload


def format_text(payload: dict[str, object]) -> str:
    chat = payload["chat"]
    lines = [f"Chat: {chat.get('title')} ({chat.get('service') or 'unknown service'})"]
    participants = payload.get("participants") or {}
    for name, info in participants.items():
        handles = info.get("handles") if isinstance(info, dict) else None
        if handles:
            lines.append(f"{name}: " + ", ".join(str(item) for item in handles))
    for note in payload.get("notes") or []:
        lines.append(f"Obs: {note}")
    lines.append("")

    current_day: str | None = None
    for message in payload["messages"]:
        stamp = str(message.get("t") or "")
        day = stamp[:10]
        if day and day != current_day:
            lines.append(f"— {day} —")
            current_day = day
        body = message.get("text") or ""
        if message.get("kind") == "voice":
            if message.get("transcript"):
                body = f"[röstmeddelande; Apple-transkribering] {body}".strip()
            else:
                body = "[röstmeddelande utan transkribering]"
        if message.get("unsent"):
            body = "[ångrat meddelande]"
        if not body and message.get("att"):
            body = "[bilaga]"
        prefix = ""
        if message.get("reply_to"):
            prefix = f"(svar på #{message['reply_to']}) "
        lines.append(f"[{stamp[11:16]}] {message.get('s')}: {prefix}{body}")
        for reaction in message.get("reactions") or []:
            lines.append(f"  ↳ {reaction.get('emoji')} från {reaction.get('by')}")
        if message.get("edited"):
            for previous in message["edited"].get("previous") or []:
                lines.append(f"  ↳ tidigare version: {previous}")
        if message.get("link"):
            link = message["link"]
            lines.append(f"  [länk] {link.get('title') or ''} {link.get('url') or ''}".rstrip())
        for attachment in message.get("att") or []:
            name = attachment.get("name") or "bilaga"
            marker = "bild" if attachment.get("image") else "bilaga"
            vision = attachment.get("vision") or {}
            detail_parts: list[str] = []
            if vision.get("labels"):
                detail_parts.append("troligen " + ", ".join(vision["labels"]))
            if vision.get("ocr"):
                detail_parts.append('text: "' + " / ".join(vision["ocr"][:3]) + '"')
            if vision.get("faces"):
                detail_parts.append(f"{vision['faces']} ansikten")
            if attachment.get("text"):
                detail_parts.append("innehåll: " + str(attachment["text"])[:160])
            suffix = f" — {'; '.join(detail_parts)}" if detail_parts else ""
            lines.append(f"  [{marker}] {name}{suffix}")
            if attachment.get("file"):
                lines.append(f"  extracted: {attachment['file']}")
    return "\n".join(lines).rstrip() + "\n"


def auto_output_filename(me_name: str, contact_name: str, date_from: str | None, date_to: str | None) -> str:
    start = bound_label(date_from, "start")
    end = bound_label(date_to, today_label())
    return f"{safe_filename_part(me_name)}-{safe_filename_part(contact_name)}-{start}-{end}-json.txt"


def resolve_output_path(args: argparse.Namespace, contact_name: str) -> Path | None:
    if not args.output:
        return None
    output = args.output
    if output == "auto":
        output = auto_output_filename(args.me_name, contact_name, args.date_from, args.date_to)
    output_path = Path(output).expanduser()
    if args.output_dir and not output_path.is_absolute():
        output_path = Path(args.output_dir).expanduser() / output_path
    return output_path


def write_or_print_payload(payload: dict[str, object], output_path: Path | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text + "\n", encoding="utf-8")
        print(str(output_path))
    else:
        print(text)


def build_parser(config: dict[str, object] | None = None) -> argparse.ArgumentParser:
    config = config or {}
    parser = argparse.ArgumentParser(description="Read local macOS Messages chats read-only.")
    parser.add_argument("--config", help="Path to a JSON configuration file.")
    parser.add_argument("--db", default=config.get("db", DEFAULT_DB), help=f"Path to chat.db. Default: {DEFAULT_DB}")
    parser.add_argument("--contact", help="Name, phone, email, chat identifier, or chat display name.")
    parser.add_argument("--contact-name", help="Readable contact name to use in output, e.g. Contact.")
    parser.add_argument("--me-name", default=config.get("me_name", DEFAULT_ME_NAME), help=f"Readable local user name. Default: {DEFAULT_ME_NAME}.")
    parser.add_argument("--chat-id", type=int, help="Specific chat ROWID to read.")
    parser.add_argument(
        "--include-all-matching-chats",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("include_all_matching_chats", False)),
        help="Merge all matching one-to-one chats for the contact/handle.",
    )
    parser.add_argument(
        "--include-group-chats",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("include_group_chats", False)),
        help="Allow group chats when --include-all-matching-chats is used.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Number of chats or messages. 0 means no limit. Omitted with --date-from/--date-to means the whole range.",
    )
    parser.add_argument("--date-from", help="Start date/time inclusive, e.g. 2026-05-22.")
    parser.add_argument("--date-to", help="End date/time inclusive, e.g. 2026-05-27 (covers the whole day).")
    parser.add_argument("--list-chats", action="store_true", help="List matching chats instead of messages.")
    parser.add_argument(
        "--resolve-contacts",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("resolve_contacts", False)),
        help="Use macOS Contacts to resolve names to phone/email identifiers.",
    )
    parser.add_argument("--describe-images", action="store_true", help="Describe image attachments via Apple's Vision framework.")
    parser.add_argument(
        "--attachment-mode",
        choices=ATTACHMENT_MODES,
        default=str(config.get("attachment_mode", "none")),
        help="Attachment handling: none, vision, extract, or both.",
    )
    parser.add_argument("--attachments-dir", default=config.get("attachments_dir"), help="Directory for copied attachments.")
    parser.add_argument(
        "--doc-text-chars",
        type=int,
        default=int(config.get("doc_text_chars", DEFAULT_DOC_TEXT_CHARS)),
        help=f"Characters of extracted PDF/DOCX/text attachment content to keep. 0 disables. Default: {DEFAULT_DOC_TEXT_CHARS}.",
    )
    parser.add_argument(
        "--session-gap-hours",
        type=float,
        default=float(config.get("session_gap_hours", DEFAULT_SESSION_GAP_HOURS)),
        help=f"Silence that starts a new conversation session. Default: {DEFAULT_SESSION_GAP_HOURS}.",
    )
    parser.add_argument(
        "--silence-days",
        type=int,
        default=int(config.get("silence_days", DEFAULT_SILENCE_DAYS)),
        help=f"Gap length reported as a silence in stats. Default: {DEFAULT_SILENCE_DAYS}.",
    )
    parser.add_argument(
        "--stats",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("stats", True)),
        help="Include the derived stats and sessions blocks. Default: on.",
    )
    parser.add_argument(
        "--include-guids",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("include_guids", False)),
        help="Keep Apple message GUIDs in the export. Off by default; ids are enough to merge exports.",
    )
    parser.add_argument(
        "--redact-handles",
        action=argparse.BooleanOptionalAction,
        default=bool(config.get("redact_handles", False)),
        help="Mask phone numbers and email addresses in handles and in message text.",
    )
    parser.add_argument(
        "--format",
        choices=OUTPUT_FORMATS,
        default=config.get("format", "compact"),
        help="Output format. compact (default) is JSON for AI analysis; text is a readable transcript; json is an alias for compact.",
    )
    parser.add_argument("--output", help='Write output to this path, or "auto" for ME-CONTACT-start-date-end-date-json.txt.')
    parser.add_argument("--output-dir", default=config.get("output_dir"), help="Directory for relative output paths.")
    return parser


def resolve_limit(args: argparse.Namespace, config: dict[str, object]) -> int | None:
    """Explicit --limit wins; a date range without --limit means the whole range."""
    if args.limit is not None:
        return None if args.limit <= 0 else args.limit
    if args.date_from or args.date_to:
        return None
    configured = config.get("limit")
    if configured is not None:
        value = int(configured)
        return None if value <= 0 else value
    return DEFAULT_LIMIT


def main() -> int:
    config_parser = argparse.ArgumentParser(add_help=False)
    config_parser.add_argument("--config")
    preliminary, _ = config_parser.parse_known_args()
    try:
        config = load_config(preliminary.config)
    except ValueError as exc:
        eprint(str(exc))
        return 2
    args = build_parser(config).parse_args()
    try:
        conn = connect_readonly(args.db)
    except Exception as exc:
        eprint(str(exc))
        eprint("Tip: grant Full Disk Access to this terminal/Codex app if chat.db is blocked.")
        return 2

    notes: list[str] = []
    db_path = expand_local_path(args.db)
    limit = resolve_limit(args, config)

    if args.list_chats:
        chats, notes = find_chats(conn, args.contact, limit or 50, args.resolve_contacts)
        if args.format == "text":
            for chat in chats:
                handles = ", ".join(str(item) for item in chat.get("handles", []))
                last = chat.get("last_date") or "unknown"
                print(f"{chat['chat_id']}: {chat['title']} [{chat['service_name']}] last={last} handles={handles}")
            for note in notes:
                print(f"Obs: {note}", file=sys.stderr)
        else:
            print(json.dumps({"database": db_path, "chats": chats, "notes": notes}, ensure_ascii=False, indent=2))
        return 0

    chat: dict[str, object] | None = None
    selected_chats: list[dict[str, object]] = []
    if args.chat_id is not None:
        chat = get_chat(conn, args.chat_id)
        if chat is None:
            eprint(f"No chat found for --chat-id {args.chat_id}")
            return 1
        selected_chats = [chat]
    else:
        chats, notes = find_chats(conn, args.contact, 200, args.resolve_contacts)
        if not chats:
            eprint("No matching chat found.")
            for note in notes:
                eprint(f"Obs: {note}")
            return 1
        if args.include_all_matching_chats:
            selected_chats = [item for item in chats if chat_has_messages(item)]
            if not args.include_group_chats:
                skipped = [item for item in selected_chats if not chat_is_one_to_one(item)]
                selected_chats = [item for item in selected_chats if chat_is_one_to_one(item)]
                if skipped:
                    notes.append(
                        "Skipped group chats: "
                        + ", ".join(f"chat_id={item['chat_id']}" for item in skipped)
                        + ". Pass --include-group-chats to include them."
                    )
            if not selected_chats:
                eprint("Only group chats matched; no one-to-one chats selected.")
                return 1
            chat = selected_chats[0]
        elif len(chats) > 1:
            notes.append(f"Multiple chats matched; using most recent chat_id={chats[0]['chat_id']}. Use --list-chats to choose.")
            chat = chats[0]
            selected_chats = [chat]
        else:
            chat = chats[0]
            selected_chats = [chat]

    try:
        date_from_ns = parse_local_date_bound(args.date_from, end_of_day=False)
        date_to_ns = parse_local_date_bound(args.date_to, end_of_day=True)
    except Exception as exc:
        eprint(f"Invalid date filter: {exc}")
        return 2

    contact_name = args.contact_name or str(chat.get("display_name") or chat.get("title") or args.contact or "Contact")
    handle_names: dict[str, str] = {}
    if args.resolve_contacts and args.contact:
        for entry in lookup_contacts(args.contact):
            name = str(entry.get("name") or contact_name)
            for key in ("phones", "emails"):
                for value in entry.get(key) or []:
                    handle_names[str(value)] = name

    messages: list[dict[str, object]] = []
    for selected_chat in selected_chats:
        messages.extend(
            get_messages_between(
                conn,
                int(selected_chat["chat_id"]),
                limit,
                date_from_ns,
                date_to_ns,
                args.me_name,
                contact_name,
                handle_names,
                is_group=not chat_is_one_to_one(selected_chat),
            )
        )
    messages.sort(key=lambda item: (item.get("date") or "", int(item.get("message_id") or 0)))
    messages = deduplicate_messages(messages)
    if limit is not None and limit > 0 and len(selected_chats) > 1:
        messages = messages[-limit:]

    attachment_mode = effective_attachment_mode(args.attachment_mode, args.describe_images)
    if attachment_mode in {"vision", "both"}:
        add_vision_descriptions(messages)
    if args.doc_text_chars > 0:
        add_document_text(messages, args.doc_text_chars)

    output_path = resolve_output_path(args, contact_name)
    attachments_dir: str | None = None
    if attachment_mode in {"extract", "both"}:
        attachments_dir = str(args.attachments_dir or Path(args.output_dir or ".") / "attachments")
        relative_to = str(output_path.parent) if output_path is not None else None
        extract_attachments(messages, attachments_dir, contact_name, relative_to)
        attachments_dir = str(Path(expand_local_path(attachments_dir) or attachments_dir).resolve())

    messages, orphan_reactions = fold_reactions(messages)
    resolve_threads(messages)
    compute_timing(messages)
    sessions = build_sessions(messages, args.session_gap_hours) if args.stats else []
    stats = (
        build_stats(messages, sessions, orphan_reactions, args.silence_days, args.session_gap_hours)
        if args.stats
        else None
    )

    payload = build_compact_payload(
        db_path,
        chat,
        selected_chats,
        messages,
        sessions,
        stats,
        orphan_reactions,
        notes,
        args.me_name,
        contact_name,
        args.date_from,
        args.date_to,
        attachment_mode,
        attachments_dir,
        args.include_guids,
        args.redact_handles,
    )

    if args.format == "text":
        text = format_text(payload)
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(text, encoding="utf-8")
            print(str(output_path))
        else:
            print(text, end="")
    else:
        write_or_print_payload(payload, output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
