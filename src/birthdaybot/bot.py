import logging
import os

import discord
from discord import app_commands
from discord.ext import tasks

from birthdaybot.db import Database
from birthdaybot.i18n import t
from birthdaybot.media import DEFAULT_MAX_MEDIA_MB, parse_media_limit_mb
from birthdaybot.scheduler import Scheduler
from birthdaybot.ui import NoticeButton, register_commands, report_error

log = logging.getLogger(__name__)


def parse_owner_ids(value: str | None) -> frozenset[int]:
    if not value or not value.strip():
        return frozenset()
    owner_ids: set[int] = set()
    for raw in value.split(","):
        token = raw.strip()
        if not token:
            continue
        if not (token.isascii() and token.isdigit() and 15 <= len(token) <= 21):
            raise ValueError("BOT_OWNER_IDS must be a comma-separated list of Discord user IDs")
        number = int(token)
        if number >= 2**63:
            raise ValueError("BOT_OWNER_IDS must be a comma-separated list of Discord user IDs")
        owner_ids.add(number)
    return frozenset(owner_ids)


class CommandTree(app_commands.CommandTree):
    async def on_error(self, interaction, error):
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(t("error.permissions"), ephemeral=True)
        else:
            await report_error(interaction, error)


class BirthdayBot(discord.Client):
    def __init__(
        self,
        database_url: str,
        test_guild_id: int | None = None,
        max_media_mb: int = DEFAULT_MAX_MEDIA_MB,
        owner_ids: frozenset[int] | set[int] | tuple[int, ...] = frozenset(),
    ):
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.db = Database(database_url)
        self.tree = CommandTree(self)
        self.scheduler = Scheduler(self)
        self.test_guild_id = test_guild_id
        self.max_media_mb = max_media_mb
        self.owner_ids = frozenset(owner_ids)
        register_commands(self)

    async def setup_hook(self):
        await self.db.open()
        self.add_dynamic_items(NoticeButton)
        if self.test_guild_id:
            guild = discord.Object(id=self.test_guild_id)
            self.tree.copy_global_to(guild=guild)
            for command in list(self.tree.get_commands(guild=guild)):
                if command.allowed_contexts is not None and not command.allowed_contexts.guild:
                    self.tree.remove_command(command.name, guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.schedule.start()

    async def on_ready(self):
        log.info("BirthdayBot connected to %s servers", len(self.guilds))
        try:
            await self.db.sync_guild_names([(guild.id, guild.name) for guild in self.guilds])
        except Exception:
            log.exception("Failed to sync server names")

    async def on_guild_join(self, guild: discord.Guild):
        try:
            await self.db.update_guild_name(guild.id, guild.name)
        except Exception:
            log.exception("Failed to update server name for guild %s", guild.id)

    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        if before.name == after.name:
            return
        try:
            await self.db.update_guild_name(after.id, after.name)
        except Exception:
            log.exception("Failed to update server name for guild %s", after.id)

    async def on_guild_remove(self, guild: discord.Guild):
        try:
            await self.db.update_guild_name(guild.id, guild.name)
        except Exception:
            log.exception("Failed to record last known server name for guild %s", guild.id)

    @tasks.loop(seconds=30)
    async def schedule(self):
        try:
            await self.scheduler.tick()
        except Exception:
            log.exception("Scheduler tick failed; will try again next tick")

    @schedule.before_loop
    async def before_schedule(self):
        await self.wait_until_ready()

    async def close(self):
        self.schedule.cancel()
        task = self.schedule.get_task()
        if task is not None:
            import asyncio

            try:
                await task
            except asyncio.CancelledError:
                pass
        await self.db.close()
        await super().close()


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    token = os.environ.get("DISCORD_TOKEN")
    database_url = os.environ.get("DATABASE_URL")
    if not token or not database_url:
        raise SystemExit("DISCORD_TOKEN and DATABASE_URL must be set")
    test_guild_id = os.environ.get("DISCORD_TEST_GUILD_ID")
    try:
        max_media_mb = parse_media_limit_mb(os.environ.get("MAX_MEDIA_MB"))
        owner_ids = parse_owner_ids(os.environ.get("BOT_OWNER_IDS"))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    bot = BirthdayBot(
        database_url,
        int(test_guild_id) if test_guild_id else None,
        max_media_mb,
        owner_ids,
    )
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
