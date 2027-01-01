import asyncio
import os
import uuid
from datetime import UTC, date, datetime, time

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo

from birthdaybot.calendar import Event
from birthdaybot.db import Database


@pytest_asyncio.fixture
async def db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = "test_" + uuid.uuid4().hex
    connection = await psycopg.AsyncConnection.connect(url, autocommit=True)
    await connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    database = Database(make_conninfo(url, options=f"-c search_path={schema}"))
    try:
        await database.open()
        yield database
    finally:
        await database.close()
        await connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        await connection.close()


async def seed(db, guild_id=1):
    await db.save_profile(guild_id, 2, 5, 1, "UTC", ["day", "week"], b"video", "birthday.mp4")
    await db.configure(guild_id, channel_id=3, enabled=True)
    return await db.get_profile(guild_id, 2)


async def test_profile_isolation_media_and_pause(db):
    await seed(db)
    await seed(db, 4)
    await db.set_enabled(1, 2, False)
    await db.save_profile(1, 2, 6, 2, "Europe/London", [], None, None)
    profile = await db.get_profile(1, 2, media=True)
    assert profile["media"] == b"video"
    assert not profile["enabled"]
    assert profile["day"] == 2
    assert profile["announcement_time"] == time(12)
    await db.set_schedule(1, 2, "Asia/Jerusalem", time(18, 30))
    profile = await db.get_profile(1, 2)
    assert (profile["timezone"], profile["announcement_time"]) == (
        "Asia/Jerusalem",
        time(18, 30),
    )
    assert (await db.get_profile(4, 2))["day"] == 1
    await db.remove_media(1, 2)
    assert (await db.get_profile(1, 2, media=True))["media"] is None
    await db.remove(1, 2)
    assert await db.get_profile(1, 2) is None
    assert await db.get_profile(4, 2) is not None


async def test_guild_birthdays_lists_active_members_by_date(db):
    await seed(db)
    await db.save_profile(1, 5, 1, 9, "UTC", [], None, None)
    await db.save_profile(1, 6, 3, 3, "UTC", [], None, None)
    await db.save_profile(1, 7, 4, 4, "UTC", [], None, None)
    await seed(db, 4)
    await db.set_enabled(1, 6, False)
    await db.membership(1, 7, False)
    assert await db.guild_birthdays(1) == [
        {"user_id": 5, "month": 1, "day": 9, "timezone": "UTC"},
        {"user_id": 2, "month": 5, "day": 1, "timezone": "UTC"},
    ]


async def test_atomic_claim_and_control_states(db):
    profile = await seed(db)
    event = Event("birthday", date(2027, 5, 1), datetime(2027, 5, 1, 12, tzinfo=UTC))
    assert not await db.claim(profile, event, 99)
    results = await asyncio.gather(db.claim(profile, event, 3), db.claim(profile, event, 3))
    assert sorted(results) == [False, True]
    reminder = Event("day", event.birthday, event.due_at)
    await db.skip(1, 2, event.birthday)
    assert not await db.claim(profile, reminder, 3)
    await db.skip(1, 2, None)
    await db.membership(1, 2, False)
    assert not await db.claim(profile, reminder, 3)
    await db.membership(1, 2, True)
    await db.configure(1, enabled=False)
    assert not await db.claim(profile, reminder, 3)
    await db.configure(1, enabled=True)
    await db.set_enabled(1, 2, False)
    assert not await db.claim(profile, reminder, 3)
    await db.set_enabled(1, 2, True)
    assert not await db.claim(profile, reminder, 3)
    profile = await db.get_profile(1, 2)
    await db.remove_media(1, 2)
    assert not await db.claim(profile, reminder, 3)
    profile = await db.get_profile(1, 2)
    assert await db.claim(profile, reminder, 3)


async def test_retention_and_rejoin(db):
    await seed(db)
    await seed(db, 4)
    await db.membership(1, 2, False)
    first_left = (await db.get_profile(1, 2))["left_at"]
    await db.membership(1, 2, False)
    assert (await db.get_profile(1, 2))["left_at"] == first_left
    await db.execute("UPDATE birthdays SET left_at = now() - INTERVAL '1 year 1 day'")
    await db.membership(4, 2, True)
    await db.cleanup()
    assert await db.get_profile(1, 2) is None
    assert (await db.get_profile(4, 2))["left_at"] is None


async def test_server_summaries_and_guild_names(db):
    await db.save_profile(
        1, 2, 5, 1, "UTC", ["day"], b"video", "birthday.mp4", guild_name="Guild One"
    )
    await db.configure(1, channel_id=3, enabled=True)
    await db.save_profile(1, 5, 6, 7, "UTC", [], None, None)
    profile = await db.get_profile(1, 2)
    event = Event("birthday", date(2027, 5, 1), datetime(2027, 5, 1, 12, tzinfo=UTC))
    assert await db.claim(profile, event, 3)

    # Updating names only touches guilds that already have saved data.
    await db.sync_guild_names([(1, "Renamed One"), (999, "Unsaved Guild")])
    await db.update_guild_name(888, "Also Unsaved")

    summaries = await db.server_summaries()
    assert summaries == [
        {
            "guild_id": 1,
            "guild_name": "Renamed One",
            "channel_id": 3,
            "enabled": True,
            "birthday_count": 2,
            "media_count": 1,
            "delivery_count": 1,
        }
    ]
    assert await db.server_summary(1) == summaries[0]
    assert await db.server_summary(999) is None


async def test_transfer_guild_data_moves_and_keeps_target_conflicts(db):
    # Source server (1): user 2 (conflicts with target) and user 3 (unique to source).
    await db.save_profile(
        1, 2, 5, 1, "UTC", ["day"], b"src-media-2", "src2.png", guild_name="Source"
    )
    await db.save_profile(1, 3, 8, 15, "Asia/Jerusalem", ["week"], b"src-media-3", "src3.mp4")
    await db.configure(1, channel_id=10, enabled=True)
    await db.claim(
        await db.get_profile(1, 2),
        Event("birthday", date(2027, 5, 1), datetime(2027, 5, 1, 12, tzinfo=UTC)),
        10,
    )
    await db.claim(
        await db.get_profile(1, 3),
        Event("birthday", date(2027, 8, 15), datetime(2027, 8, 15, 9, tzinfo=UTC)),
        10,
    )
    await db.membership(1, 3, False)

    # Target server (4): already configured and has user 2.
    await db.save_profile(4, 2, 11, 20, "Europe/London", [], b"tgt-media-2", "tgt2.png")
    await db.configure(4, channel_id=40, enabled=True, guild_name="Old Target")

    assert await db.transfer_conflicts(1, 4) == 1

    # Default skip mode moves non-conflicting user 3 and leaves conflicting user 2 in source.
    result = await db.transfer_guild_data(1, 4, target_guild_name="New Target", overwrite=False)
    assert result == {
        "transferred_birthdays": 1,
        "skipped_birthdays": 1,
        "overwritten_birthdays": 0,
        "transferred_deliveries": 1,
    }

    # Conflicting user 2 remains in source; moved user 3 was removed from source.
    assert await db.settings(1) is not None
    assert await db.get_profile(1, 2) is not None
    assert await db.get_profile(1, 3) is None

    # Target preserves channel/enabled, keeps user 2, moves user 3 with left_at cleared.
    target_settings = await db.settings(4)
    assert target_settings == {
        "guild_id": 4,
        "channel_id": 40,
        "enabled": True,
        "guild_name": "New Target",
    }
    kept = await db.get_profile(4, 2, media=True)
    assert (kept["month"], kept["day"], kept["media"]) == (11, 20, b"tgt-media-2")
    moved = await db.get_profile(4, 3, media=True)
    assert (moved["month"], moved["day"], moved["media"], moved["left_at"]) == (
        8,
        15,
        b"src-media-3",
        None,
    )
    target_export = await db.export_guild_data(4, include_media=False)
    assert [(d["user_id"], d["birthday"]) for d in target_export["deliveries"]] == [
        (3, date(2027, 8, 15))
    ]

    # Overwrite mode replaces conflicting user 2 on target and deletes source completely.
    ow_result = await db.transfer_guild_data(1, 4, target_guild_name="New Target", overwrite=True)
    assert ow_result == {
        "transferred_birthdays": 1,
        "skipped_birthdays": 0,
        "overwritten_birthdays": 1,
        "transferred_deliveries": 1,
    }
    assert await db.settings(1) is None
    overwritten = await db.get_profile(4, 2, media=True)
    assert (overwritten["month"], overwritten["day"], overwritten["media"]) == (
        5,
        1,
        b"src-media-2",
    )

    # Transferring from a server with no data returns None.
    assert await db.transfer_guild_data(1, 4) is None

    # Transferring to a brand-new server with 0 conflicts deletes source and leaves target disabled.
    result2 = await db.transfer_guild_data(4, 5, target_guild_name="Fresh Target")
    assert result2 == {
        "transferred_birthdays": 2,
        "skipped_birthdays": 0,
        "overwritten_birthdays": 0,
        "transferred_deliveries": 2,
    }
    assert await db.settings(4) is None
    assert await db.settings(5) == {
        "guild_id": 5,
        "channel_id": None,
        "enabled": False,
        "guild_name": "Fresh Target",
    }


async def test_export_and_delete_guild_data(db):
    await db.save_profile(
        1, 2, 5, 1, "UTC", ["day"], b"video", "birthday.mp4", guild_name="Export Guild"
    )
    await db.configure(1, channel_id=3, enabled=True)
    await db.claim(
        await db.get_profile(1, 2),
        Event("birthday", date(2027, 5, 1), datetime(2027, 5, 1, 12, tzinfo=UTC)),
        3,
    )

    with_media = await db.export_guild_data(1, include_media=True)
    assert with_media["settings"]["guild_name"] == "Export Guild"
    assert with_media["birthdays"][0]["media"] == b"video"
    assert len(with_media["deliveries"]) == 1

    without_media = await db.export_guild_data(1, include_media=False)
    assert without_media["birthdays"][0]["media"] is None
    assert without_media["birthdays"][0]["media_name"] == "birthday.mp4"

    assert await db.delete_guild_data(1) is True
    assert await db.delete_guild_data(1) is False
    assert await db.export_guild_data(1) is None
