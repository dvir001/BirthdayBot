import re
from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from birthdaybot.bot import BirthdayBot, parse_owner_ids
from birthdaybot.ui import (
    REGION_PREFIXES,
    TIMEZONES,
    AnnouncementTimeModal,
    BirthdayModal,
    ConfirmLeaveView,
    ConfirmTransferView,
    Dashboard,
    NoticeButton,
    TimezoneWizard,
    birthday_list,
    notice_view,
    parse_guild_id,
    region_timezones,
    server_list_pages,
    timezone_groups,
)


async def test_modal_uses_native_labels_and_upload():
    modal = BirthdayModal(SimpleNamespace(max_media_mb=20), 1, 2, 2)
    payload = modal.to_dict()
    assert len(payload["components"]) == 3
    assert all(component["type"] == 18 for component in payload["components"])
    assert payload["components"][-1]["component"]["type"] == 19
    assert payload["components"][-1]["label"] == "Birthday media (max 20 MB)"
    assert payload["components"][1]["component"]["min_values"] == 0
    assert modal.timezone == "UTC"
    assert modal.announcement_time == time(12)


def test_timezone_wizard_covers_canonical_zones_within_discord_limits():
    covered = set()
    for region in REGION_PREFIXES:
        groups = timezone_groups(region)
        assert len(groups) <= 25
        assert all(len(zones) <= 25 for key, label, zones in groups)
        covered.update(region_timezones(region))
    assert covered == set(TIMEZONES)

    wizard = TimezoneWizard(None, 1, 2, 2, time(12))
    assert len(wizard.children[0].options) == len(REGION_PREFIXES)


def test_dashboard_has_combined_schedule_control():
    profile = {
        "enabled": True,
        "media_name": None,
        "skip_date": None,
    }
    controls = Dashboard(None, 1, 2, 2, profile).children
    labels = {item.label for item in controls}
    assert {"Edit birthday", "Edit schedule"} <= labels
    assert "Timezone" not in labels
    assert "Post time" not in labels
    assert [item.label for item in controls[:2]] == ["Edit birthday", "Edit schedule"]
    assert controls[0].row == controls[1].row
    pause = next(
        index for index, item in enumerate(controls) if item.label == "Pause participation"
    )
    assert controls[pause + 1].label == "Skip next birthday"
    assert controls[pause].row == controls[pause + 1].row == 1


def test_announcement_time_modal_defaults_to_saved_time():
    modal = AnnouncementTimeModal(None, 1, 2, 2, "Asia/Jerusalem", time(18, 30))
    assert modal.timezone == "Asia/Jerusalem"
    assert modal.value.default == "18:30"


async def test_schedule_modal_saves_timezone_and_time_together(monkeypatch):
    db = SimpleNamespace(set_schedule=AsyncMock())
    bot = SimpleNamespace(db=db)
    modal = AnnouncementTimeModal(bot, 1, 2, 3, "America/Phoenix", time(12))
    modal.value._value = "18:30"
    interaction = SimpleNamespace(
        guild_id=1,
        user=SimpleNamespace(id=3),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    refreshed = AsyncMock(return_value=("dashboard", None))
    monkeypatch.setattr("birthdaybot.ui.dashboard", refreshed)

    await modal.on_submit(interaction)

    db.set_schedule.assert_awaited_once_with(1, 2, "America/Phoenix", time(18, 30))
    refreshed.assert_awaited_once_with(bot, 1, 2, 3)


async def test_notice_is_persistent_and_restores():
    view = notice_view({"guild_id": 1, "user_id": 2}, date(2027, 1, 1))
    assert view.is_persistent()
    item = view.children[0]
    assert len(item.custom_id) <= 100
    match = re.fullmatch(NoticeButton.__discord_ui_compiled_template__, item.custom_id)
    restored = await NoticeButton.from_custom_id(None, item, match)
    assert restored.guild_id == 1
    assert restored.user_id == 2
    assert restored.birthday == date(2027, 1, 1)


async def test_notice_rejects_other_users():
    interaction = SimpleNamespace(user=SimpleNamespace(id=3), response=AsyncMock())
    button = NoticeButton("skip", 1, 2, date(2027, 1, 1))
    await button.callback(interaction)
    interaction.response.send_message.assert_awaited_once()


async def test_commands_register_without_login():
    bot = BirthdayBot("postgresql://localhost/test")
    assert {command.name for command in bot.tree.get_commands()} == {
        "birthday",
        "birthdays",
        "birthday-admin",
        "admin",
    }
    assert not bot.intents.members
    assert not bot.intents.message_content
    assert len(bot.tree.get_command("birthday-admin").commands) == 2
    owner = bot.tree.get_command("admin")
    assert {sub.name for sub in owner.commands} == {"servers", "transfer", "export", "leave"}
    assert (
        owner.allowed_contexts.guild,
        owner.allowed_contexts.dm_channel,
        owner.allowed_contexts.private_channel,
    ) == (False, True, False)
    assert owner.to_dict(bot.tree)["contexts"] == [1]
    for command in bot.tree.get_commands():
        assert len(command.description) <= 100
        if isinstance(command, discord.app_commands.Group):
            for sub in command.commands:
                assert len(sub.description) <= 100
                for param in sub.parameters:
                    assert len(param.description) <= 100
    await bot.close()


def test_birthday_list_formats_and_splits():
    now = datetime(2027, 6, 15, 12, tzinfo=UTC)
    assert birthday_list([], now) == [
        "No birthdays are set up in this server yet. Use /birthday to add yours."
    ]
    rows = [
        {"user_id": 3, "month": 1, "day": 2, "timezone": "UTC"},
        {"user_id": 4, "month": 6, "day": 15, "timezone": "Asia/Tokyo"},
        {"user_id": 5, "month": 12, "day": 25, "timezone": "UTC"},
    ]
    stamp = {
        user: int(datetime(*moment, tzinfo=UTC).timestamp())
        for user, moment in [(3, (2028, 1, 2)), (4, (2027, 6, 14, 15)), (5, (2027, 12, 25))]
    }
    lines = {
        3: f"02/01 (<t:{stamp[3]}:R>): <@3>",
        4: f"15/06 (<t:{stamp[4]}:R>): <@4>",
        5: f"25/12 (<t:{stamp[5]}:R>): <@5>",
    }
    title = "**Birthdays in this server**"
    assert birthday_list(rows, now) == ["\n".join([title, lines[4], lines[5], lines[3]])]
    first = f"{title}\n{lines[4]}"
    assert birthday_list(rows, now, limit=len(first) + len(lines[5])) == [
        first,
        f"{lines[5]}\n{lines[3]}",
    ]


async def test_birthdays_command_lists_privately():
    bot = BirthdayBot("postgresql://localhost/test")
    rows = [{"user_id": 3, "month": 7, "day": 4, "timezone": "UTC"}]
    bot.db = SimpleNamespace(guild_birthdays=AsyncMock(return_value=rows), close=AsyncMock())
    interaction = SimpleNamespace(
        guild_id=1,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    await bot.tree.get_command("birthdays").callback(interaction)

    bot.db.guild_birthdays.assert_awaited_once_with(1)
    page = interaction.followup.send.await_args
    assert page.kwargs == {"ephemeral": True}
    assert re.fullmatch(
        r"\*\*Birthdays in this server\*\*\n04/07 \(<t:\d+:R>\): <@3>", page.args[0]
    )
    await bot.close()


async def test_admin_can_open_default_setup_for_another_member():
    bot = BirthdayBot("postgresql://localhost/test")
    bot.db = SimpleNamespace(get_profile=AsyncMock(return_value=None), close=AsyncMock())
    response = SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock())
    admin = SimpleNamespace(id=2, guild_permissions=SimpleNamespace(manage_guild=True))
    target = SimpleNamespace(id=3)
    interaction = SimpleNamespace(guild_id=1, user=admin, response=response)

    await bot.tree.get_command("birthday").callback(interaction, target)

    modal = response.send_modal.await_args.args[0]
    assert (modal.user_id, modal.operator_id) == (3, 2)
    assert (modal.timezone, modal.announcement_time) == ("UTC", time(12))
    await bot.close()


async def test_non_admin_cannot_manage_another_member():
    bot = BirthdayBot("postgresql://localhost/test")
    bot.db = SimpleNamespace(get_profile=AsyncMock(), close=AsyncMock())
    response = SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock())
    user = SimpleNamespace(id=2, guild_permissions=SimpleNamespace(manage_guild=False))
    interaction = SimpleNamespace(guild_id=1, user=user, response=response)

    await bot.tree.get_command("birthday").callback(interaction, SimpleNamespace(id=3))

    response.send_message.assert_awaited_once()
    bot.db.get_profile.assert_not_awaited()
    await bot.close()


async def test_expired_notice_cannot_pause_new_settings():
    db = SimpleNamespace(
        get_profile=AsyncMock(
            return_value={
                "month": 1,
                "day": 1,
                "timezone": "UTC",
                "announcement_time": time(12),
            }
        ),
        set_enabled=AsyncMock(),
        skip=AsyncMock(),
    )
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=2),
        client=SimpleNamespace(db=db),
        response=AsyncMock(),
        followup=AsyncMock(),
    )
    await NoticeButton("pause", 1, 2, date(2001, 1, 1)).callback(interaction)
    db.set_enabled.assert_not_awaited()
    db.skip.assert_not_awaited()


def test_parse_owner_ids():
    assert parse_owner_ids(None) == frozenset()
    assert parse_owner_ids("   ") == frozenset()
    assert parse_owner_ids("123456789012345678") == frozenset({123456789012345678})
    assert parse_owner_ids(" 111111111111111111, 222222222222222222 ,111111111111111111, ") == (
        frozenset({111111111111111111, 222222222222222222})
    )
    for bad in ("abc", "0", "-5", "123", "111 222", "123_456", str(2**63)):
        with pytest.raises(ValueError, match="BOT_OWNER_IDS"):
            parse_owner_ids(bad)


def test_parse_guild_id():
    assert parse_guild_id(" 123456789012345678 ") == 123456789012345678
    for bad in ("", "0", "-1", "123", "abc", "12 34", str(2**63)):
        assert parse_guild_id(bad) is None


async def test_setup_hook_excludes_dm_only_commands_from_test_guild_sync(monkeypatch):
    bot = BirthdayBot("postgresql://localhost/test", test_guild_id=999)
    bot.db = SimpleNamespace(open=AsyncMock(), close=AsyncMock())
    sync = AsyncMock()
    monkeypatch.setattr(bot.tree, "sync", sync)
    monkeypatch.setattr(bot.schedule, "start", Mock())
    monkeypatch.setattr(bot.schedule, "cancel", Mock())
    monkeypatch.setattr(bot.schedule, "get_task", Mock(return_value=None))

    await bot.setup_hook()

    sync.assert_awaited_once()
    guild = sync.await_args.kwargs["guild"]
    assert guild.id == 999
    guild_commands = {command.name for command in bot.tree.get_commands(guild=guild)}
    assert guild_commands == {"birthday", "birthdays", "birthday-admin"}
    admin_cmd = bot.tree.get_command("admin")
    assert admin_cmd is not None
    assert (
        admin_cmd.allowed_contexts.guild,
        admin_cmd.allowed_contexts.dm_channel,
        admin_cmd.allowed_contexts.private_channel,
    ) == (False, True, False)
    assert (admin_cmd.allowed_installs.guild, admin_cmd.allowed_installs.user) == (True, False)
    await bot.close()


def test_server_list_pages_formats_connected_and_left_servers():
    guilds = [
        SimpleNamespace(id=200000000000000000, name="Zeta"),
        SimpleNamespace(id=100000000000000000, name="Alpha *Guild*"),
    ]
    summaries = [
        {
            "guild_id": 100000000000000000,
            "guild_name": "Alpha *Guild*",
            "channel_id": 50,
            "enabled": True,
            "birthday_count": 3,
            "media_count": 1,
            "delivery_count": 4,
        },
        {
            "guild_id": 300000000000000000,
            "guild_name": "Old Guild",
            "channel_id": 60,
            "enabled": False,
            "birthday_count": 2,
            "media_count": 0,
            "delivery_count": 5,
        },
        {
            "guild_id": 400000000000000000,
            "guild_name": None,
            "channel_id": None,
            "enabled": False,
            "birthday_count": 0,
            "media_count": 0,
            "delivery_count": 0,
        },
    ]

    pages = server_list_pages(guilds, summaries)
    assert len(pages) == 1
    body = pages[0]
    assert "**Connected servers (2)**" in body
    assert (
        "- Alpha \\*Guild\\* (`100000000000000000`) — "
        "3 birthdays (1 media), 4 deliveries, scheduling Enabled"
    ) in body
    assert "- Zeta (`200000000000000000`) — no saved data" in body
    assert "**Left servers with saved data (2)**" in body
    assert "- Old Guild (`300000000000000000`) — 2 birthdays (0 media), 5 deliveries" in body
    assert "- Unknown server (`400000000000000000`) — 0 birthdays (0 media), 0 deliveries" in body

    active_only = server_list_pages(guilds, summaries, status="active")[0]
    assert "**Connected servers (2)**" in active_only
    assert "Left servers with saved data" not in active_only

    left_only = server_list_pages(guilds, summaries, status="left")[0]
    assert "**Left servers with saved data (2)**" in left_only
    assert "Connected servers" not in left_only

    split_pages = server_list_pages(guilds, summaries, limit=120)
    assert len(split_pages) > 1
    assert all(len(page) <= 120 for page in split_pages)


async def test_owner_commands_enforce_dm_and_owner_ids():
    owner = 111111111111111111
    bot = BirthdayBot("postgresql://localhost/test", owner_ids={owner})
    bot.db = SimpleNamespace(server_summaries=AsyncMock(return_value=[]), close=AsyncMock())
    servers_cmd = bot.tree.get_command("admin").get_command("servers")

    guild_interaction = SimpleNamespace(
        guild_id=10,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await servers_cmd.callback(guild_interaction)
    guild_interaction.response.send_message.assert_awaited_once()
    assert "direct message" in guild_interaction.response.send_message.await_args.args[0]
    bot.db.server_summaries.assert_not_awaited()

    stranger_interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=999999999999999999),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await servers_cmd.callback(stranger_interaction)
    stranger_interaction.response.send_message.assert_awaited_once()
    assert "bot owners" in stranger_interaction.response.send_message.await_args.args[0]
    bot.db.server_summaries.assert_not_awaited()

    owner_interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await servers_cmd.callback(owner_interaction)
    bot.db.server_summaries.assert_awaited_once()
    owner_interaction.followup.send.assert_awaited_once()
    await bot.close()


async def test_owner_transfer_confirms_and_moves_data(monkeypatch):
    owner = 111111111111111111
    src_id = 100000000000000001
    dst_id = 200000000000000002
    bot = BirthdayBot("postgresql://localhost/test", owner_ids={owner})
    source_summary = {
        "guild_id": src_id,
        "guild_name": "Old Server",
        "channel_id": 10,
        "enabled": True,
        "birthday_count": 3,
        "media_count": 1,
        "delivery_count": 2,
    }
    bot.db = SimpleNamespace(
        server_summary=AsyncMock(return_value=source_summary),
        transfer_conflicts=AsyncMock(return_value=1),
        transfer_guild_data=AsyncMock(
            return_value={
                "transferred_birthdays": 2,
                "skipped_birthdays": 1,
                "overwritten_birthdays": 0,
                "transferred_deliveries": 2,
            }
        ),
        close=AsyncMock(),
    )
    target_guild = SimpleNamespace(id=dst_id, name="New Server")
    monkeypatch.setattr(bot, "get_guild", lambda gid: target_guild if gid == dst_id else None)

    transfer_cmd = bot.tree.get_command("admin").get_command("transfer")
    interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=AsyncMock())),
    )
    await transfer_cmd.callback(interaction, str(src_id), str(dst_id), "skip")

    view = interaction.followup.send.await_args.kwargs["view"]
    assert isinstance(view, ConfirmTransferView)
    assert view.confirm.style == discord.ButtonStyle.primary
    confirm_interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    assert await view.interaction_check(confirm_interaction)
    await view.confirm.callback(confirm_interaction)

    bot.db.transfer_guild_data.assert_awaited_once_with(
        src_id, dst_id, target_guild_name="New Server", overwrite=False
    )
    result_text = confirm_interaction.edit_original_response.await_args.kwargs["content"]
    assert "2 birthdays moved" in result_text
    assert "Skipped 1 conflicting birthdays" in result_text

    # Overwrite with conflicts warns and styles button as danger.
    bot.db.transfer_guild_data = AsyncMock(
        return_value={
            "transferred_birthdays": 3,
            "skipped_birthdays": 0,
            "overwritten_birthdays": 1,
            "transferred_deliveries": 2,
        }
    )
    ow_interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=AsyncMock())),
    )
    await transfer_cmd.callback(ow_interaction, str(src_id), str(dst_id), "overwrite")
    ow_view = ow_interaction.followup.send.await_args.kwargs["view"]
    assert ow_view.confirm.style == discord.ButtonStyle.danger
    assert "overwritten permanently" in ow_interaction.followup.send.await_args.args[0]

    ow_confirm = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await ow_view.confirm.callback(ow_confirm)
    bot.db.transfer_guild_data.assert_awaited_once_with(
        src_id, dst_id, target_guild_name="New Server", overwrite=True
    )
    assert (
        "Overwrote 1 conflicting" in ow_confirm.edit_original_response.await_args.kwargs["content"]
    )
    await bot.close()


async def test_owner_export_sends_zip_parts_and_skipped_note(monkeypatch):
    owner = 111111111111111111
    gid = 100000000000000001
    bot = BirthdayBot("postgresql://localhost/test", owner_ids={owner})
    export_data = {
        "settings": {
            "guild_id": gid,
            "guild_name": "Archive Guild",
            "channel_id": 5,
            "enabled": True,
        },
        "birthdays": [
            {
                "user_id": 1,
                "month": 1,
                "day": 2,
                "timezone": "UTC",
                "announcement_time": time(12),
                "reminders": [],
                "enabled": True,
                "skip_date": None,
                "left_at": None,
                "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                "media": b"a" * 500,
                "media_name": "birthday-media.png",
            },
            {
                "user_id": 2,
                "month": 3,
                "day": 4,
                "timezone": "UTC",
                "announcement_time": time(12),
                "reminders": [],
                "enabled": True,
                "skip_date": None,
                "left_at": None,
                "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                "media": b"b" * 500,
                "media_name": "birthday-media.png",
            },
            {
                "user_id": 3,
                "month": 5,
                "day": 6,
                "timezone": "UTC",
                "announcement_time": time(12),
                "reminders": [],
                "enabled": True,
                "skip_date": None,
                "left_at": None,
                "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
                "media": b"c" * 2000,
                "media_name": "birthday-media.mp4",
            },
        ],
        "deliveries": [],
    }
    bot.db = SimpleNamespace(
        export_guild_data=AsyncMock(return_value=export_data),
        close=AsyncMock(),
    )
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: None)

    export_cmd = bot.tree.get_command("admin").get_command("export")
    interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        filesize_limit=1000,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await export_cmd.callback(interaction, str(gid), True)

    bot.db.export_guild_data.assert_awaited_once_with(gid, include_media=True)
    calls = interaction.followup.send.await_args_list
    assert len(calls) >= 2
    assert "Skipped 1 media file(s)" in calls[0].args[0]
    assert "3" in calls[0].args[0]
    assert calls[0].kwargs["file"].filename.startswith(f"birthdaybot-server-{gid}-part1-of-")
    await bot.close()


async def test_owner_leave_keeps_or_deletes_data(monkeypatch):
    owner = 111111111111111111
    gid = 100000000000000001
    bot = BirthdayBot("postgresql://localhost/test", owner_ids={owner})
    summary = {
        "guild_id": gid,
        "guild_name": "Bye Guild",
        "channel_id": 5,
        "enabled": True,
        "birthday_count": 1,
        "media_count": 0,
        "delivery_count": 0,
    }
    guild = SimpleNamespace(id=gid, name="Bye Guild", leave=AsyncMock())
    bot.db = SimpleNamespace(
        server_summary=AsyncMock(return_value=summary),
        update_guild_name=AsyncMock(),
        delete_guild_data=AsyncMock(return_value=True),
        close=AsyncMock(),
    )
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == gid else None)

    leave_cmd = bot.tree.get_command("admin").get_command("leave")

    # Default: keep saved data
    interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=AsyncMock())),
    )
    await leave_cmd.callback(interaction, str(gid), False)
    view = interaction.followup.send.await_args.kwargs["view"]
    assert isinstance(view, ConfirmLeaveView)
    confirm_interaction = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await view.confirm.callback(confirm_interaction)
    bot.db.update_guild_name.assert_awaited_once_with(gid, "Bye Guild")
    guild.leave.assert_awaited_once()
    bot.db.delete_guild_data.assert_not_awaited()
    assert "kept" in confirm_interaction.edit_original_response.await_args.kwargs["content"]

    # Optional: delete_data=True
    guild.leave.reset_mock()
    interaction2 = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=AsyncMock())),
    )
    await leave_cmd.callback(interaction2, str(gid), True)
    view2 = interaction2.followup.send.await_args.kwargs["view"]
    confirm_interaction2 = SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=owner),
        response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )
    await view2.confirm.callback(confirm_interaction2)
    guild.leave.assert_awaited_once()
    bot.db.delete_guild_data.assert_awaited_once_with(gid)
    assert "deleted" in confirm_interaction2.edit_original_response.await_args.kwargs["content"]
    await bot.close()


async def test_admin_autocomplete_and_timeout(monkeypatch):
    owner = 111111111111111111
    active_id = 600000000000000001
    left_id = 600000000000000002
    active = SimpleNamespace(id=active_id, name="Alpha Guild")
    bot = BirthdayBot("postgresql://localhost/test", owner_ids={owner})
    bot._connection._guilds = {active_id: active}
    bot.db = SimpleNamespace(
        close=AsyncMock(),
        server_summaries=AsyncMock(
            return_value=[
                {"guild_id": active_id, "guild_name": "Alpha Guild", "birthday_count": 3},
                {"guild_id": left_id, "guild_name": "Beta Left", "birthday_count": 5},
            ]
        ),
    )

    admin_group = bot.tree.get_command("admin")
    leave_ac = admin_group.get_command("leave")._params["server"].autocomplete
    export_ac = admin_group.get_command("export")._params["server"].autocomplete

    stranger = SimpleNamespace(guild_id=None, user=SimpleNamespace(id=999999999999999999))
    dm_owner = SimpleNamespace(guild_id=None, user=SimpleNamespace(id=owner))
    assert await leave_ac(stranger, "") == []
    assert await export_ac(stranger, "") == []

    active_choices = await leave_ac(dm_owner, "alpha")
    assert [(c.value, "Alpha Guild" in c.name) for c in active_choices] == [(str(active_id), True)]
    assert await leave_ac(dm_owner, "beta") == []

    data_choices = await export_ac(dm_owner, "beta")
    assert len(data_choices) == 1
    assert data_choices[0].value == str(left_id)
    assert "[left]" in data_choices[0].name and "5 birthdays" in data_choices[0].name

    view = ConfirmLeaveView(bot, owner, active_id, False)
    view.message = SimpleNamespace(edit=AsyncMock())
    await view.on_timeout()
    view.message.edit.assert_awaited_once()
    assert "expired" in view.message.edit.await_args.kwargs["content"]
    await bot.close()
