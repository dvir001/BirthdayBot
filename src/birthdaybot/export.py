import io
import json
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import PurePath

from birthdaybot.media import MEDIA_TYPES

EXPORT_FORMAT_VERSION = 1
DEFAULT_EXPORT_MAX_BYTES = 10 * 1024 * 1024
ZIP_EOCD_BYTES = 22
ZIP_ENTRY_HEADER_BYTES = 76


@dataclass(frozen=True)
class ExportPart:
    filename: str
    data: bytes


@dataclass(frozen=True)
class SkippedMedia:
    user_id: int
    filename: str
    size_bytes: int


@dataclass(frozen=True)
class ExportArchive:
    parts: list[ExportPart]
    skipped_media: list[SkippedMedia]
    birthday_count: int
    included_media_count: int
    delivery_count: int


def safe_media_extension(media_name: str | None) -> str:
    if not media_name:
        return ".bin"
    extension = PurePath(media_name).suffix.lower()
    return extension if extension in MEDIA_TYPES else ".bin"


def _isoformat(value: date | datetime | time | None) -> str | None:
    return value.isoformat() if value is not None else None


def _stored_entry_size(name: str, data_len: int) -> int:
    return ZIP_ENTRY_HEADER_BYTES + 2 * len(name.encode("utf-8")) + data_len


def _pack_zip(entries: list[tuple[str, bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w") as archive:
        for name, content, compress_type in entries:
            info = zipfile.ZipInfo(name)
            info.compress_type = compress_type
            archive.writestr(info, content)
    return buffer.getvalue()


def build_server_export_zips(
    data: dict,
    *,
    guild_name: str | None = None,
    include_media: bool = True,
    max_bytes: int = DEFAULT_EXPORT_MAX_BYTES,
    exported_at: datetime | None = None,
) -> ExportArchive:
    settings = data["settings"]
    guild_id = settings["guild_id"]
    resolved_name = guild_name if guild_name is not None else settings.get("guild_name")
    timestamp = exported_at or datetime.now(UTC)

    birthdays_payload = []
    media_entries: list[tuple[str, bytes]] = []
    skipped_media: list[SkippedMedia] = []

    for row in data["birthdays"]:
        raw_media = row.get("media")
        media_bytes = bytes(raw_media) if include_media and raw_media is not None else None
        media_path = None
        media_included = False
        if row.get("media_name") or raw_media is not None:
            extension = safe_media_extension(row.get("media_name"))
            media_path = f"media/{row['user_id']}{extension}"
        if media_bytes is not None and media_path is not None:
            if ZIP_EOCD_BYTES + _stored_entry_size(media_path, len(media_bytes)) <= max_bytes:
                media_entries.append((media_path, media_bytes))
                media_included = True
            else:
                skipped_media.append(SkippedMedia(row["user_id"], media_path, len(media_bytes)))
        birthdays_payload.append(
            {
                "user_id": row["user_id"],
                "month": row["month"],
                "day": row["day"],
                "timezone": row["timezone"],
                "announcement_time": _isoformat(row["announcement_time"]),
                "reminders": list(row["reminders"]),
                "enabled": row["enabled"],
                "skip_date": _isoformat(row["skip_date"]),
                "left_at": _isoformat(row["left_at"]),
                "updated_at": _isoformat(row["updated_at"]),
                "media_name": row["media_name"],
                "media_file": media_path,
                "media_included": media_included,
            }
        )

    deliveries_payload = [
        {
            "user_id": row["user_id"],
            "birthday": _isoformat(row["birthday"]),
            "kind": row["kind"],
            "attempted_at": _isoformat(row["attempted_at"]),
            "status": row["status"],
        }
        for row in data["deliveries"]
    ]

    payload = {
        "format_version": EXPORT_FORMAT_VERSION,
        "exported_at": timestamp.isoformat(),
        "guild_id": guild_id,
        "guild_name": resolved_name,
        "include_media": include_media,
        "settings": {
            "channel_id": settings["channel_id"],
            "enabled": settings["enabled"],
        },
        "birthdays": birthdays_payload,
        "deliveries": deliveries_payload,
    }
    json_bytes = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    json_entry = ("data.json", json_bytes, zipfile.ZIP_DEFLATED)
    json_only_zip = _pack_zip([json_entry])
    if len(json_only_zip) > max_bytes:
        raise ValueError("error.export_too_large")

    raw_parts: list[bytes] = []
    current_entries: list[tuple[str, bytes, int]] = [json_entry]
    current_size = len(json_only_zip)

    for entry_name, media_bytes in media_entries:
        addition = _stored_entry_size(entry_name, len(media_bytes))
        if current_size + addition > max_bytes:
            packed = (
                json_only_zip
                if len(current_entries) == 1 and current_entries[0][0] == "data.json"
                else _pack_zip(current_entries)
            )
            raw_parts.append(packed)
            current_entries = []
            current_size = ZIP_EOCD_BYTES
        current_entries.append((entry_name, media_bytes, zipfile.ZIP_STORED))
        current_size += addition

    if len(current_entries) == 1 and current_entries[0][0] == "data.json":
        raw_parts.append(json_only_zip)
    else:
        raw_parts.append(_pack_zip(current_entries))

    total = len(raw_parts)
    if total == 1:
        parts = [ExportPart(f"birthdaybot-server-{guild_id}.zip", raw_parts[0])]
    else:
        parts = [
            ExportPart(f"birthdaybot-server-{guild_id}-part{index}-of-{total}.zip", blob)
            for index, blob in enumerate(raw_parts, start=1)
        ]

    return ExportArchive(
        parts=parts,
        skipped_media=skipped_media,
        birthday_count=len(birthdays_payload),
        included_media_count=len(media_entries),
        delivery_count=len(deliveries_payload),
    )
