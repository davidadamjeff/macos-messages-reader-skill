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
import subprocess
import sys
import urllib.parse


APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)
DEFAULT_DB = "~/Library/Messages/chat.db"
DEFAULT_ME_NAME = "Me"
ATTACHMENT_MODES = ("none", "vision", "extract", "both")
CONFIG_KEYS = {
    "attachment_mode",
    "attachments_dir",
    "db",
    "format",
    "include_all_matching_chats",
    "include_group_chats",
    "limit",
    "me_name",
    "output_dir",
    "resolve_contacts",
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
    if abs_raw > 10_000_000_000_000:
        seconds = raw / 1_000_000_000
    elif abs_raw > 10_000_000_000:
        seconds = raw / 1_000_000_000
    else:
        seconds = raw
    return APPLE_EPOCH + dt.timedelta(seconds=seconds)


def iso_local(value: int | float | None) -> str | None:
    when = apple_time_to_datetime(value)
    if when is None:
        return None
    return when.astimezone().isoformat(timespec="seconds")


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
    text = value.replace("\uFFFC", "").strip()
    text = re.sub(r"\s+", " ", text)
    for pattern, replacement in SMILEY_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def list_chats(conn: sqlite3.Connection, query: str | None, limit: int) -> list[dict[str, object]]:
    clauses: list[str] = []
    params: list[object] = []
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
        LIMIT ?
    """
    params.append(limit)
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
    limit: int,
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

    candidates = [chat for chat in list_chats(conn, None, 2000) if chat_has_messages(chat)]
    matched = [chat for chat in candidates if chat_matches_identifiers(chat, identifiers)]
    combined = unique_chats(direct + matched)
    combined.sort(key=lambda item: str(item.get("last_date") or ""), reverse=True)
    if not combined:
        notes.append("Contacts resolved, but none of those identifiers matched a Messages chat.")
    elif len(combined) > len(direct):
        notes.append("Included additional chats matched through macOS Contacts identifiers.")
    return combined[:limit], notes


def get_chat(conn: sqlite3.Connection, chat_id: int) -> dict[str, object] | None:
    rows = [
        chat
        for chat in list_chats(conn, None, 5000)
        if int(chat["chat_id"]) == int(chat_id)
    ]
    return rows[0] if rows else None


def get_chats(conn: sqlite3.Connection, chat_ids: list[int]) -> list[dict[str, object]]:
    if not chat_ids:
        return []
    wanted = {int(chat_id) for chat_id in chat_ids}
    return [chat for chat in list_chats(conn, None, 5000) if int(chat["chat_id"]) in wanted]


def get_messages(conn: sqlite3.Connection, chat_id: int, limit: int) -> list[dict[str, object]]:
    return get_messages_between(conn, chat_id, limit, None, None, DEFAULT_ME_NAME, None)


def datetime_to_apple_ns(value: dt.datetime) -> int:
    return int((value.astimezone(dt.timezone.utc) - APPLE_EPOCH).total_seconds() * 1_000_000_000)


def parse_local_date_bound(value: str | None, end_of_day: bool = False) -> int | None:
    if not value:
        return None
    raw = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed_date = dt.date.fromisoformat(raw)
        if end_of_day:
            local_dt = dt.datetime.combine(parsed_date, dt.time.max.replace(microsecond=0)).astimezone()
        else:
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
        optional_col(msg_cols, "m", "is_from_me"),
        optional_col(msg_cols, "m", "is_audio_message"),
        optional_col(msg_cols, "m", "service"),
        optional_col(msg_cols, "m", "handle_id"),
        optional_col(msg_cols, "m", "cache_has_attachments"),
        optional_col(msg_cols, "m", "associated_message_guid"),
        optional_col(msg_cols, "m", "associated_message_type"),
        "h.id AS handle",
        "cmj.message_date AS chat_message_date",
    ]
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
        LEFT JOIN handle h ON h.ROWID = m.handle_id
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(m.date, cmj.message_date) DESC, m.ROWID DESC
        {limit_clause}
    """
    rows = list(conn.execute(sql, params))
    rows.reverse()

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
        remote_name = contact_name or row["handle"] or "Andra"
        sender_name = me_name if is_from_me else remote_name

        message = {
            "message_id": row["message_id"],
            "chat_id": chat_id,
            "guid": row["guid"],
            "date": iso_local(row["date"] if row["date"] is not None else row["chat_message_date"]),
            "display_date": display_time(row["date"] if row["date"] is not None else row["chat_message_date"]),
            "sender": sender_name,
            "sender_name": sender_name,
            "sender_role": "me" if is_from_me else "contact",
            "is_from_me": is_from_me,
            "handle": row["handle"],
            "service": row["service"],
            "message_type": "audio" if is_audio_message else "message",
            "text": normalized,
            "transcription": normalized_transcription or None,
            "transcription_source": "apple_messages" if normalized_transcription else None,
            "transcription_available": bool(normalized_transcription),
            "tapback": tapback,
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
        message.get("sender_role"),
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


def is_image_attachment(path: str | None, mime_type: str | None, uti: str | None) -> bool:
    if mime_type and str(mime_type).lower().startswith("image/"):
        return True
    if uti and "image" in str(uti).lower():
        return True
    if path and Path(path).suffix.lower() in IMAGE_EXTENSIONS:
        return True
    return False


def describe_image(path: str) -> dict[str, object] | None:
    if not os.path.exists(path):
        return {"ok": False, "error": f"File not found: {path}"}
    script = Path(__file__).with_name("vision_describe.swift")
    swift = shutil.which("swift")
    xcrun = shutil.which("xcrun")
    if swift:
        cmd = [swift, str(script), path]
    elif xcrun:
        cmd = [xcrun, "swift", str(script), path]
    else:
        return {"ok": False, "error": "Swift command not found; install Apple Command Line Tools."}
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Apple Vision timed out."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode != 0 and not proc.stdout.strip():
        return {"ok": False, "error": proc.stderr.strip() or f"Vision exited {proc.returncode}"}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip()}


def add_vision_descriptions(messages: list[dict[str, object]]) -> None:
    for message in messages:
        for attachment in message.get("attachments", []):
            if not isinstance(attachment, dict):
                continue
            path = attachment.get("path")
            if attachment.get("is_image") and isinstance(path, str):
                attachment["vision"] = describe_image(path)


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
) -> None:
    root = Path(expand_local_path(destination_dir) or destination_dir).resolve()
    contact_dir = root / safe_filename_part(contact_name)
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
            except OSError as exc:
                attachment["extraction_error"] = str(exc)


def vision_summary(payload: dict[str, object] | None) -> str:
    if not payload:
        return ""
    if not payload.get("ok"):
        return f"Vision: {payload.get('error', 'failed')}"
    parts: list[str] = []
    labels = payload.get("labels")
    if isinstance(labels, list) and labels:
        names = [str(item.get("label")) for item in labels[:4] if isinstance(item, dict)]
        if names:
            parts.append("troligen " + ", ".join(names))
    texts = payload.get("texts")
    if isinstance(texts, list) and texts:
        snippets = [str(item.get("text")) for item in texts[:3] if isinstance(item, dict)]
        if snippets:
            parts.append('text: "' + " / ".join(snippets) + '"')
    face_count = payload.get("face_count")
    if isinstance(face_count, int) and face_count > 0:
        parts.append(f"{face_count} ansikte{'n' if face_count != 1 else ''}")
    return "; ".join(parts)


def format_text(payload: dict[str, object]) -> str:
    chat = payload["chat"]
    lines = [
        f"Chat: {chat['title']} ({chat['service_name'] or 'unknown service'})",
    ]
    handles = chat.get("handles")
    if handles:
        lines.append("Deltagare: " + ", ".join(str(item) for item in handles))
    notes = payload.get("notes") or []
    for note in notes:
        lines.append(f"Obs: {note}")
    lines.append("")

    for message in payload["messages"]:
        body = message.get("text") or ""
        if message.get("message_type") == "audio":
            if message.get("transcription_available"):
                body = f"[röstmeddelande; Apple-transkribering] {body}".strip()
            else:
                body = "[röstmeddelande utan transkribering]"
        tapback = message.get("tapback")
        if tapback and body and str(tapback.get("emoji")) not in body:
            body = f"{tapback.get('emoji')} {body}".strip()
        if not body and message.get("attachments"):
            body = "[bilaga]"
        sender = message["sender"]
        lines.append(f"[{message['display_date']}] {sender}: {body}")
        for attachment in message.get("attachments", []):
            name = attachment.get("transfer_name") or attachment.get("filename") or "bilaga"
            path = attachment.get("path")
            marker = "bild" if attachment.get("is_image") else "bilaga"
            detail = vision_summary(attachment.get("vision") if isinstance(attachment, dict) else None)
            suffix = f" — {detail}" if detail else ""
            lines.append(f"  [{marker}] {name}{suffix}")
            if path:
                lines.append(f"  path: {path}")
            exported_path = attachment.get("exported_path")
            if exported_path:
                lines.append(f"  extracted: {exported_path}")
    return "\n".join(lines).rstrip() + "\n"


def build_schema_key() -> dict[str, object]:
    return {
        "purpose": "Export of a local macOS Messages conversation. The file is JSON even when the filename ends in -json.txt.",
        "encoding": "UTF-8; emoji and normalized text smileys are preserved as Unicode characters.",
        "conversation": {
            "me_name": "Local user name used for messages where is_from_me is true.",
            "contact_name": "Readable contact name used for messages where is_from_me is false.",
            "source": "Read-only export from ~/Library/Messages/chat.db.",
        },
        "message_fields": {
            "message_id": "SQLite message ROWID from chat.db.",
            "guid": "Apple Messages message GUID.",
            "date": "Local ISO-8601 timestamp.",
            "display_date": "Human-readable local timestamp.",
            "sender": "Readable sender name, e.g. Me or Contact.",
            "sender_name": "Same readable sender name as sender.",
            "sender_role": "me for the local user, contact for the other person.",
            "is_from_me": "True when the local macOS account sent the message.",
            "handle": "Raw phone/email handle from Messages, when available.",
            "service": "iMessage/SMS service label from Messages.",
            "message_type": "message for ordinary events or audio for native Messages voice messages.",
            "text": "Decoded message text; for transcribed voice messages this contains Apple's transcription.",
            "transcription": "Apple's stored IMAudioTranscription text for a voice message; null when unavailable.",
            "transcription_source": "apple_messages when the transcription came from the attributed message body.",
            "transcription_available": "True only when Apple stored a non-empty voice-message transcription.",
            "tapback": "Reaction metadata for tapbacks/custom reactions; null for normal messages.",
            "attachments": "Attachment metadata; image attachments may include local Apple Vision output.",
        },
        "tapback_fields": {
            "type": "Apple associated_message_type.",
            "name": "Normalized reaction name when known.",
            "emoji": "Rendered reaction emoji/text.",
            "target_guid": "GUID of the message being reacted to when available.",
            "removed": "True for removed reactions.",
        },
        "attachment_fields": {
            "path": "Local attachment path from Messages.",
            "is_image": "True for image-like attachments.",
            "vision": "Apple Vision labels/OCR/face count when --describe-images was used and the file was available.",
            "exported_path": "Copied attachment path when attachment_mode is extract or both.",
            "extraction_error": "Copy error when an attachment could not be extracted.",
        },
    }


def build_payload(
    db_path: str | None,
    chat: dict[str, object],
    messages: list[dict[str, object]],
    notes: list[str],
    me_name: str,
    contact_name: str,
    date_from: str | None,
    date_to: str | None,
) -> dict[str, object]:
    return {
        "schema_key": build_schema_key(),
        "export": {
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "date_from": date_from,
            "date_to": date_to,
            "me_name": me_name,
            "contact_name": contact_name,
            "format_note": "This is JSON data. The recommended export filename ends with -json.txt for readability in plain text tools.",
        },
        "database": db_path,
        "chat": chat,
        "participants": {
            "me": {"name": me_name, "role": "me"},
            "contact": {"name": contact_name, "role": "contact", "handles": chat.get("handles", [])},
        },
        "messages": messages,
        "notes": notes,
    }


def auto_output_filename(me_name: str, contact_name: str, date_from: str | None, date_to: str | None) -> str:
    start = bound_label(date_from, "start")
    end = bound_label(date_to, today_label())
    return f"{safe_filename_part(me_name)}-{safe_filename_part(contact_name)}-{start}-{end}-json.txt"


def write_or_print_payload(payload: dict[str, object], args: argparse.Namespace) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        output = args.output
        if output == "auto":
            output = auto_output_filename(args.me_name, args.contact_name, args.date_from, args.date_to)
        output_path = Path(output).expanduser()
        if args.output_dir and not output_path.is_absolute():
            output_path = Path(args.output_dir).expanduser() / output_path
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
    parser.add_argument("--limit", type=int, default=int(config.get("limit", 10)), help="Number of chats or messages to return.")
    parser.add_argument("--date-from", help="Start date/time inclusive, e.g. 2026-05-22.")
    parser.add_argument("--date-to", help="End date/time inclusive, e.g. 2026-05-27.")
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
    parser.add_argument("--format", choices=["text", "json"], default=config.get("format", "text"), help="Output format.")
    parser.add_argument("--output", help='Write JSON to this path, or "auto" for ME-CONTACT-start-date-end-date-json.txt.')
    parser.add_argument("--output-dir", default=config.get("output_dir"), help="Directory for relative output paths.")
    return parser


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

    if args.list_chats:
        chats, notes = find_chats(conn, args.contact, args.limit, args.resolve_contacts)
        payload = {"database": db_path, "chats": chats, "notes": notes}
        if args.format == "json":
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for chat in chats:
                handles = ", ".join(str(item) for item in chat.get("handles", []))
                last = chat.get("last_date") or "unknown"
                print(f"{chat['chat_id']}: {chat['title']} [{chat['service_name']}] last={last} handles={handles}")
            for note in notes:
                print(f"Obs: {note}", file=sys.stderr)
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
        chats, notes = find_chats(conn, args.contact, max(args.limit, 10), args.resolve_contacts)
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
    limit = args.limit
    if args.date_from or args.date_to:
        limit = limit if limit and limit > 0 else None
    contact_name = args.contact_name or str(chat.get("display_name") or chat.get("title") or args.contact or "Contact")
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
            )
        )
    messages.sort(key=lambda item: (item.get("date") or "", int(item.get("message_id") or 0)))
    messages = deduplicate_messages(messages)
    if limit is not None and limit > 0 and len(selected_chats) > 1:
        messages = messages[-limit:]
    attachment_mode = effective_attachment_mode(args.attachment_mode, args.describe_images)
    if attachment_mode in {"vision", "both"}:
        add_vision_descriptions(messages)
    attachments_dir: str | None = None
    if attachment_mode in {"extract", "both"}:
        attachments_dir = str(args.attachments_dir or Path(args.output_dir or ".") / "attachments")
        extract_attachments(messages, attachments_dir, contact_name)
    payload = build_payload(db_path, chat, messages, notes, args.me_name, contact_name, args.date_from, args.date_to)
    payload["chats"] = selected_chats
    payload["export"]["attachment_mode"] = attachment_mode
    payload["export"]["attachments_dir"] = str(Path(attachments_dir).expanduser().resolve()) if attachments_dir else None
    if args.format == "json":
        write_or_print_payload(payload, args)
    else:
        print(format_text(payload), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
