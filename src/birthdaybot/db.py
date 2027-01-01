from datetime import date, time
from importlib.resources import files

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

PROFILE_COLUMNS = """
    guild_id, user_id, month, day, timezone, announcement_time, reminders, enabled, skip_date,
    left_at, updated_at, media_name
"""

SERVER_SUMMARY_QUERY = """
    SELECT
        g.guild_id,
        g.guild_name,
        g.channel_id,
        g.enabled,
        COALESCE(b.birthday_count, 0) AS birthday_count,
        COALESCE(b.media_count, 0) AS media_count,
        COALESCE(d.delivery_count, 0) AS delivery_count
    FROM guild_settings g
    LEFT JOIN (
        SELECT
            guild_id,
            COUNT(*) AS birthday_count,
            COUNT(media) AS media_count
        FROM birthdays
        GROUP BY guild_id
    ) b ON b.guild_id = g.guild_id
    LEFT JOIN (
        SELECT guild_id, COUNT(*) AS delivery_count
        FROM deliveries
        GROUP BY guild_id
    ) d ON d.guild_id = g.guild_id
"""


class Database:
    def __init__(self, url: str):
        self.pool = AsyncConnectionPool(
            url,
            min_size=1,
            max_size=5,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row},
        )

    async def open(self):
        await self.pool.open(wait=True)
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(481975001)")
            await connection.execute(files("birthdaybot").joinpath("schema.sql").read_text())

    async def close(self):
        await self.pool.close()

    async def execute(self, query: str, params: tuple = ()):
        async with self.pool.connection() as connection:
            return await connection.execute(query, params)

    async def get_profile(self, guild_id: int, user_id: int, *, media: bool = False):
        columns = "*" if media else PROFILE_COLUMNS
        cursor = await self.execute(
            f"SELECT {columns} FROM birthdays WHERE guild_id = %s AND user_id = %s",
            (guild_id, user_id),
        )
        return await cursor.fetchone()

    async def save_profile(
        self,
        guild_id: int,
        user_id: int,
        month: int,
        day: int,
        timezone: str,
        reminders: list[str],
        media: bytes | None,
        media_name: str | None,
        announcement_time: time = time(12),
        *,
        guild_name: str | None = None,
    ):
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute(
                """INSERT INTO guild_settings (guild_id, guild_name)
                   VALUES (%s, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET
                    guild_name = COALESCE(EXCLUDED.guild_name, guild_settings.guild_name)""",
                (guild_id, guild_name),
            )
            await connection.execute(
                """INSERT INTO birthdays
                    (guild_id, user_id, month, day, timezone, reminders,
                     media, media_name, announcement_time)
                                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (guild_id, user_id) DO UPDATE SET
                    month = EXCLUDED.month, day = EXCLUDED.day, timezone = EXCLUDED.timezone,
                                        announcement_time = EXCLUDED.announcement_time,
                    reminders = EXCLUDED.reminders,
                    media = COALESCE(EXCLUDED.media, birthdays.media),
                    media_name = COALESCE(EXCLUDED.media_name, birthdays.media_name),
                    left_at = NULL, updated_at = now()""",
                (
                    guild_id,
                    user_id,
                    month,
                    day,
                    timezone,
                    reminders,
                    media,
                    media_name,
                    announcement_time,
                ),
            )

    async def set_schedule(
        self, guild_id: int, user_id: int, timezone: str, announcement_time: time
    ):
        await self.execute(
            """UPDATE birthdays SET timezone = %s, announcement_time = %s, updated_at = now()
               WHERE guild_id = %s AND user_id = %s""",
            (timezone, announcement_time, guild_id, user_id),
        )

    async def set_enabled(self, guild_id: int, user_id: int, enabled: bool):
        await self.execute(
            """UPDATE birthdays SET enabled = %s, updated_at = now()
               WHERE guild_id = %s AND user_id = %s""",
            (enabled, guild_id, user_id),
        )

    async def skip(self, guild_id: int, user_id: int, birthday: date | None):
        await self.execute(
            "UPDATE birthdays SET skip_date = %s WHERE guild_id = %s AND user_id = %s",
            (birthday, guild_id, user_id),
        )

    async def remove_media(self, guild_id: int, user_id: int):
        await self.execute(
            """UPDATE birthdays SET media = NULL, media_name = NULL, updated_at = now()
               WHERE guild_id = %s AND user_id = %s""",
            (guild_id, user_id),
        )

    async def remove(self, guild_id: int, user_id: int):
        async with self.pool.connection() as connection, connection.transaction():
            for table in ("birthdays", "deliveries"):
                await connection.execute(
                    f"DELETE FROM {table} WHERE guild_id = %s AND user_id = %s", (guild_id, user_id)
                )

    async def settings(self, guild_id: int):
        cursor = await self.execute("SELECT * FROM guild_settings WHERE guild_id = %s", (guild_id,))
        return await cursor.fetchone()

    async def configure(
        self, guild_id: int, *, channel_id=None, enabled=None, guild_name: str | None = None
    ):
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute(
                """INSERT INTO guild_settings (guild_id, guild_name)
                   VALUES (%s, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET
                    guild_name = COALESCE(EXCLUDED.guild_name, guild_settings.guild_name)""",
                (guild_id, guild_name),
            )
            if channel_id is not None:
                await connection.execute(
                    "UPDATE guild_settings SET channel_id = %s WHERE guild_id = %s",
                    (channel_id, guild_id),
                )
            if enabled is not None:
                await connection.execute(
                    "UPDATE guild_settings SET enabled = %s WHERE guild_id = %s",
                    (enabled, guild_id),
                )

    async def update_guild_name(self, guild_id: int, guild_name: str):
        await self.execute(
            "UPDATE guild_settings SET guild_name = %s WHERE guild_id = %s",
            (guild_name, guild_id),
        )

    async def sync_guild_names(self, guilds: list[tuple[int, str]]):
        if not guilds:
            return
        async with self.pool.connection() as connection, connection.transaction():
            async with connection.cursor() as cursor:
                await cursor.executemany(
                    "UPDATE guild_settings SET guild_name = %s WHERE guild_id = %s",
                    [(name, guild_id) for guild_id, name in guilds],
                )

    async def server_summaries(self) -> list[dict]:
        cursor = await self.execute(f"{SERVER_SUMMARY_QUERY} ORDER BY g.guild_id")
        return await cursor.fetchall()

    async def server_summary(self, guild_id: int) -> dict | None:
        cursor = await self.execute(
            f"{SERVER_SUMMARY_QUERY} WHERE g.guild_id = %s",
            (guild_id,),
        )
        return await cursor.fetchone()

    async def transfer_conflicts(self, source_guild_id: int, target_guild_id: int) -> int:
        cursor = await self.execute(
            """SELECT COUNT(*) AS count
               FROM birthdays s
               JOIN birthdays t
                 ON t.guild_id = %s AND t.user_id = s.user_id
               WHERE s.guild_id = %s""",
            (target_guild_id, source_guild_id),
        )
        return (await cursor.fetchone())["count"]

    async def transfer_guild_data(
        self,
        source_guild_id: int,
        target_guild_id: int,
        *,
        target_guild_name: str | None = None,
        overwrite: bool = False,
    ) -> dict | None:
        if source_guild_id == target_guild_id:
            raise ValueError("Source and target servers must differ")
        async with self.pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT guild_id FROM guild_settings
                   WHERE guild_id IN (%s, %s)
                   ORDER BY guild_id
                   FOR UPDATE""",
                (source_guild_id, target_guild_id),
            )
            locked = {row["guild_id"] for row in await cursor.fetchall()}
            if source_guild_id not in locked:
                return None
            await connection.execute(
                """INSERT INTO guild_settings (guild_id, guild_name)
                   VALUES (%s, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET
                    guild_name = COALESCE(EXCLUDED.guild_name, guild_settings.guild_name)""",
                (target_guild_id, target_guild_name),
            )
            cursor = await connection.execute(
                "SELECT COUNT(*) AS count FROM birthdays WHERE guild_id = %s",
                (source_guild_id,),
            )
            total_birthdays = (await cursor.fetchone())["count"]
            if overwrite:
                cursor = await connection.execute(
                    """SELECT COUNT(*) AS count
                       FROM birthdays s
                       JOIN birthdays t
                         ON t.guild_id = %s AND t.user_id = s.user_id
                       WHERE s.guild_id = %s""",
                    (target_guild_id, source_guild_id),
                )
                overwritten_birthdays = (await cursor.fetchone())["count"]
                cursor = await connection.execute(
                    """INSERT INTO birthdays (
                           guild_id, user_id, month, day, timezone, announcement_time,
                           reminders, enabled, skip_date, left_at, updated_at, media, media_name
                       )
                       SELECT
                           %s, user_id, month, day, timezone, announcement_time,
                           reminders, enabled, skip_date, NULL, now(), media, media_name
                       FROM birthdays
                       WHERE guild_id = %s
                       ON CONFLICT (guild_id, user_id) DO UPDATE SET
                           month = EXCLUDED.month,
                           day = EXCLUDED.day,
                           timezone = EXCLUDED.timezone,
                           announcement_time = EXCLUDED.announcement_time,
                           reminders = EXCLUDED.reminders,
                           enabled = EXCLUDED.enabled,
                           skip_date = EXCLUDED.skip_date,
                           left_at = NULL,
                           updated_at = now(),
                           media = EXCLUDED.media,
                           media_name = EXCLUDED.media_name
                       RETURNING user_id""",
                    (target_guild_id, source_guild_id),
                )
                transferred_user_ids = [row["user_id"] for row in await cursor.fetchall()]
                transferred_deliveries = 0
                if transferred_user_ids:
                    cursor = await connection.execute(
                        """INSERT INTO deliveries (
                               guild_id, user_id, birthday, kind, attempted_at, status
                           )
                           SELECT %s, user_id, birthday, kind, attempted_at, status
                           FROM deliveries
                           WHERE guild_id = %s AND user_id = ANY(%s::bigint[])
                           ON CONFLICT (guild_id, user_id, birthday, kind) DO UPDATE SET
                               attempted_at = EXCLUDED.attempted_at,
                               status = EXCLUDED.status
                           RETURNING user_id""",
                        (target_guild_id, source_guild_id, transferred_user_ids),
                    )
                    transferred_deliveries = len(await cursor.fetchall())
                await connection.execute(
                    "DELETE FROM guild_settings WHERE guild_id = %s",
                    (source_guild_id,),
                )
                return {
                    "transferred_birthdays": len(transferred_user_ids),
                    "skipped_birthdays": 0,
                    "overwritten_birthdays": overwritten_birthdays,
                    "transferred_deliveries": transferred_deliveries,
                }

            cursor = await connection.execute(
                """INSERT INTO birthdays (
                       guild_id, user_id, month, day, timezone, announcement_time,
                       reminders, enabled, skip_date, left_at, updated_at, media, media_name
                   )
                   SELECT
                       %s, user_id, month, day, timezone, announcement_time,
                       reminders, enabled, skip_date, NULL, now(), media, media_name
                   FROM birthdays
                   WHERE guild_id = %s
                   ON CONFLICT (guild_id, user_id) DO NOTHING
                   RETURNING user_id""",
                (target_guild_id, source_guild_id),
            )
            transferred_user_ids = [row["user_id"] for row in await cursor.fetchall()]
            transferred_deliveries = 0
            if transferred_user_ids:
                cursor = await connection.execute(
                    """INSERT INTO deliveries (
                           guild_id, user_id, birthday, kind, attempted_at, status
                       )
                       SELECT %s, user_id, birthday, kind, attempted_at, status
                       FROM deliveries
                       WHERE guild_id = %s AND user_id = ANY(%s::bigint[])
                       ON CONFLICT (guild_id, user_id, birthday, kind) DO NOTHING
                       RETURNING user_id""",
                    (target_guild_id, source_guild_id, transferred_user_ids),
                )
                transferred_deliveries = len(await cursor.fetchall())
                await connection.execute(
                    "DELETE FROM deliveries WHERE guild_id = %s AND user_id = ANY(%s::bigint[])",
                    (source_guild_id, transferred_user_ids),
                )
                await connection.execute(
                    "DELETE FROM birthdays WHERE guild_id = %s AND user_id = ANY(%s::bigint[])",
                    (source_guild_id, transferred_user_ids),
                )
            skipped_birthdays = total_birthdays - len(transferred_user_ids)
            if skipped_birthdays == 0:
                await connection.execute(
                    "DELETE FROM guild_settings WHERE guild_id = %s",
                    (source_guild_id,),
                )
            return {
                "transferred_birthdays": len(transferred_user_ids),
                "skipped_birthdays": skipped_birthdays,
                "overwritten_birthdays": 0,
                "transferred_deliveries": transferred_deliveries,
            }

    async def export_guild_data(self, guild_id: int, *, include_media: bool = True) -> dict | None:
        media_column = "media" if include_media else "NULL::BYTEA AS media"
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor = await connection.execute(
                """SELECT guild_id, guild_name, channel_id, enabled
                   FROM guild_settings
                   WHERE guild_id = %s""",
                (guild_id,),
            )
            settings = await cursor.fetchone()
            if settings is None:
                return None
            cursor = await connection.execute(
                f"""SELECT user_id, month, day, timezone, announcement_time, reminders,
                           enabled, skip_date, left_at, updated_at, {media_column}, media_name
                    FROM birthdays
                    WHERE guild_id = %s
                    ORDER BY user_id""",
                (guild_id,),
            )
            birthdays = await cursor.fetchall()
            cursor = await connection.execute(
                """SELECT user_id, birthday, kind, attempted_at, status
                   FROM deliveries
                   WHERE guild_id = %s
                   ORDER BY attempted_at, user_id, birthday, kind""",
                (guild_id,),
            )
            deliveries = await cursor.fetchall()
            return {
                "settings": settings,
                "birthdays": birthdays,
                "deliveries": deliveries,
            }

    async def delete_guild_data(self, guild_id: int) -> bool:
        cursor = await self.execute(
            "DELETE FROM guild_settings WHERE guild_id = %s RETURNING guild_id",
            (guild_id,),
        )
        return await cursor.fetchone() is not None

    async def profiles(self):
        cursor = await self.execute(f"SELECT {PROFILE_COLUMNS} FROM birthdays")
        return await cursor.fetchall()

    async def guild_birthdays(self, guild_id: int):
        cursor = await self.execute(
            """SELECT user_id, month, day, timezone FROM birthdays
               WHERE guild_id = %s AND enabled AND left_at IS NULL
               ORDER BY month, day, user_id""",
            (guild_id,),
        )
        return await cursor.fetchall()

    async def membership(self, guild_id: int, user_id: int, present: bool):
        await self.execute(
            """UPDATE birthdays SET left_at = CASE WHEN %s THEN NULL
               ELSE COALESCE(left_at, now()) END WHERE guild_id = %s AND user_id = %s""",
            (present, guild_id, user_id),
        )

    async def cleanup(self):
        async with self.pool.connection() as connection, connection.transaction():
            await connection.execute(
                """DELETE FROM deliveries USING birthdays WHERE
                   deliveries.guild_id = birthdays.guild_id
                   AND deliveries.user_id = birthdays.user_id
                   AND birthdays.left_at <= now() - INTERVAL '1 year'"""
            )
            await connection.execute(
                "DELETE FROM birthdays WHERE left_at <= now() - INTERVAL '1 year'"
            )
            await connection.execute(
                "DELETE FROM deliveries WHERE attempted_at < now() - INTERVAL '2 years'"
            )

    async def claim(self, profile: dict, event, channel_id: int) -> bool:
        cursor = await self.execute(
            """INSERT INTO deliveries (guild_id, user_id, birthday, kind)
               SELECT b.guild_id, b.user_id, %s, %s FROM birthdays b
               JOIN guild_settings g USING (guild_id)
               WHERE b.guild_id = %s AND b.user_id = %s AND b.enabled AND g.enabled
                 AND g.channel_id = %s AND b.left_at IS NULL
                 AND b.skip_date IS DISTINCT FROM %s AND b.updated_at = %s
               ON CONFLICT DO NOTHING RETURNING kind""",
            (
                event.birthday,
                event.kind,
                profile["guild_id"],
                profile["user_id"],
                channel_id,
                event.birthday,
                profile["updated_at"],
            ),
        )
        return await cursor.fetchone() is not None

    async def finish(self, profile: dict, event, status: str):
        await self.execute(
            """UPDATE deliveries SET status = %s
               WHERE guild_id = %s AND user_id = %s AND birthday = %s AND kind = %s""",
            (status, profile["guild_id"], profile["user_id"], event.birthday, event.kind),
        )
