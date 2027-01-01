import io
import json
import zipfile
from datetime import UTC, date, datetime, time

import pytest

from birthdaybot.export import build_server_export_zips, safe_media_extension


def sample_export_data():
    return {
        "settings": {
            "guild_id": 123456789012345678,
            "guild_name": "Stored Name",
            "channel_id": 987654321098765432,
            "enabled": True,
        },
        "birthdays": [
            {
                "user_id": 1001,
                "month": 5,
                "day": 1,
                "timezone": "UTC",
                "announcement_time": time(12, 30),
                "reminders": ["day", "week"],
                "enabled": True,
                "skip_date": None,
                "left_at": None,
                "updated_at": datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
                "media": b"\x89PNG\r\n\x1a\n" + b"a" * 64,
                "media_name": "birthday-media.png",
            },
            {
                "user_id": 1002,
                "month": 12,
                "day": 25,
                "timezone": "Asia/Jerusalem",
                "announcement_time": time(9, 0),
                "reminders": [],
                "enabled": False,
                "skip_date": date(2027, 12, 25),
                "left_at": datetime(2026, 7, 1, 0, 0, tzinfo=UTC),
                "updated_at": datetime(2026, 6, 2, 10, 0, tzinfo=UTC),
                "media": b"arbitrary-bytes",
                "media_name": "../../evil.exe",
            },
        ],
        "deliveries": [
            {
                "user_id": 1001,
                "birthday": date(2026, 5, 1),
                "kind": "birthday",
                "attempted_at": datetime(2026, 5, 1, 12, 30, tzinfo=UTC),
                "status": "sent",
            }
        ],
    }


def test_safe_media_extension_rejects_untrusted_names():
    assert safe_media_extension("photo.PNG") == ".png"
    assert safe_media_extension("../../weird/video.mp4") == ".mp4"
    assert safe_media_extension("../../evil.exe") == ".bin"
    assert safe_media_extension(None) == ".bin"


def test_build_single_zip_export_with_media():
    data = sample_export_data()
    exported_at = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    archive = build_server_export_zips(
        data,
        guild_name="Live Name",
        include_media=True,
        max_bytes=1024 * 1024,
        exported_at=exported_at,
    )

    assert len(archive.parts) == 1
    assert archive.parts[0].filename == "birthdaybot-server-123456789012345678.zip"
    assert archive.skipped_media == []
    assert (archive.birthday_count, archive.included_media_count, archive.delivery_count) == (
        2,
        2,
        1,
    )

    with zipfile.ZipFile(io.BytesIO(archive.parts[0].data)) as zf:
        assert set(zf.namelist()) == {"data.json", "media/1001.png", "media/1002.bin"}
        payload = json.loads(zf.read("data.json").decode("utf-8"))
        assert payload["format_version"] == 1
        assert payload["exported_at"] == exported_at.isoformat()
        assert payload["guild_id"] == 123456789012345678
        assert payload["guild_name"] == "Live Name"
        assert payload["include_media"] is True
        assert payload["settings"] == {"channel_id": 987654321098765432, "enabled": True}
        assert payload["birthdays"][0]["media_file"] == "media/1001.png"
        assert payload["birthdays"][0]["media_included"] is True
        assert payload["birthdays"][1]["media_file"] == "media/1002.bin"
        assert payload["birthdays"][1]["media_included"] is True
        assert payload["deliveries"][0]["birthday"] == "2026-05-01"
        assert zf.read("media/1001.png") == data["birthdays"][0]["media"]
        assert zf.read("media/1002.bin") == b"arbitrary-bytes"


def test_build_zip_export_without_media():
    data = sample_export_data()
    archive = build_server_export_zips(data, include_media=False, max_bytes=1024 * 1024)

    assert len(archive.parts) == 1
    assert archive.included_media_count == 0
    assert archive.skipped_media == []
    with zipfile.ZipFile(io.BytesIO(archive.parts[0].data)) as zf:
        assert zf.namelist() == ["data.json"]
        payload = json.loads(zf.read("data.json").decode("utf-8"))
        assert payload["include_media"] is False
        assert payload["guild_name"] == "Stored Name"
        assert all(not row["media_included"] for row in payload["birthdays"])


def test_build_zip_export_splits_across_multiple_parts():
    data = sample_export_data()
    data["birthdays"] = [
        {
            "user_id": user_id,
            "month": 1,
            "day": user_id,
            "timezone": "UTC",
            "announcement_time": time(12),
            "reminders": [],
            "enabled": True,
            "skip_date": None,
            "left_at": None,
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
            "media": bytes([user_id]) * 400,
            "media_name": "birthday-media.png",
        }
        for user_id in (1, 2, 3)
    ]
    max_bytes = 900
    archive = build_server_export_zips(data, include_media=True, max_bytes=max_bytes)

    assert len(archive.parts) >= 2
    assert archive.skipped_media == []
    assert archive.included_media_count == 3
    names = {}
    for index, part in enumerate(archive.parts, start=1):
        assert (
            part.filename
            == f"birthdaybot-server-123456789012345678-part{index}-of-{len(archive.parts)}.zip"
        )
        assert len(part.data) <= max_bytes
        with zipfile.ZipFile(io.BytesIO(part.data)) as zf:
            for member in zf.namelist():
                assert member not in names
                names[member] = zf.read(member)

    assert "data.json" in names
    assert names["media/1.png"] == bytes([1]) * 400
    assert names["media/2.png"] == bytes([2]) * 400
    assert names["media/3.png"] == bytes([3]) * 400


def test_build_zip_export_skips_individually_oversized_media():
    data = sample_export_data()
    data["birthdays"][0]["media"] = b"x" * 2000
    data["birthdays"][1]["media"] = b"y" * 50
    max_bytes = 1200
    archive = build_server_export_zips(data, include_media=True, max_bytes=max_bytes)

    assert len(archive.skipped_media) == 1
    assert archive.skipped_media[0].user_id == 1001
    assert archive.included_media_count == 1
    assert all(len(part.data) <= max_bytes for part in archive.parts)

    members = {}
    for part in archive.parts:
        with zipfile.ZipFile(io.BytesIO(part.data)) as zf:
            for name in zf.namelist():
                members[name] = zf.read(name)

    assert "media/1001.png" not in members
    assert members["media/1002.bin"] == b"y" * 50
    payload = json.loads(members["data.json"].decode("utf-8"))
    assert payload["birthdays"][0]["media_included"] is False
    assert payload["birthdays"][1]["media_included"] is True


def test_build_zip_export_errors_when_json_alone_exceeds_limit():
    data = sample_export_data()
    with pytest.raises(ValueError, match=r"error\.export_too_large"):
        build_server_export_zips(data, include_media=False, max_bytes=50)
