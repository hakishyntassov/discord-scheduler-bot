import math
import re
import logging
from collections import defaultdict
from datetime import datetime
import asyncpg
from contextlib import asynccontextmanager
from config import DATABASE_PUBLIC_URL
from time_parse import to_minutes, minutes_to_label

logger = logging.getLogger(__name__)

pool: asyncpg.Pool | None = None

async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_PUBLIC_URL, min_size=1, max_size=20)

    async with pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id             BIGSERIAL PRIMARY KEY,
            title          TEXT NOT NULL,
            channel_id     BIGINT NOT NULL,
            guild_id       BIGINT NOT NULL,
            message_id     BIGINT NOT NULL,
            count_members  INTEGER NOT NULL,
            start_timep    TIMESTAMPTZ NOT NULL,
            end_timep      TIMESTAMPTZ,
            created_at     TIMESTAMPTZ DEFAULT NOW()
        );
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS event_joins (
            event_id    BIGINT NOT NULL,
            user_id     BIGINT NOT NULL,
            submitted   BOOLEAN DEFAULT FALSE,
            joined_at   TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (event_id, user_id),
            FOREIGN KEY (event_id)
                REFERENCES events(id)
                ON DELETE CASCADE
        );
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS availability (
            availability_id BIGSERIAL PRIMARY KEY,
            event_id        BIGINT NOT NULL,
            user_id         BIGINT NOT NULL,
            weekday         INTEGER NOT NULL,
            start_date      DATE NOT NULL,
            start_time      INTEGER NOT NULL,
            end_time        INTEGER NOT NULL,
            is_preferred    BOOLEAN DEFAULT FALSE,
            FOREIGN KEY (event_id)
                REFERENCES events(id)
                ON DELETE CASCADE
        );
        """)

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS rsvp (
            rsvp_id BIGSERIAL PRIMARY KEY,
            event_id BIGINT NOT NULL,
            user_id  BIGINT NOT NULL,
            status   INTEGER NOT NULL,
            FOREIGN KEY (event_id)
                REFERENCES events(id)
                ON DELETE CASCADE,
            UNIQUE (event_id, user_id)
        );
        """)

        await conn.execute("""
        ALTER TABLE availability
        ALTER COLUMN start_date TYPE TIMESTAMPTZ;
        """)

        await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_availability_event_id
        ON availability(event_id);
        """)

        # ---- in-channel picker (/schedule) ----
        await conn.execute("""
        ALTER TABLE events ADD COLUMN IF NOT EXISTS creator_id       BIGINT;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS description      TEXT;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS location         TEXT;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS day_start_hour   INTEGER;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS day_end_hour     INTEGER;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS status           TEXT NOT NULL DEFAULT 'open';
        ALTER TABLE events ADD COLUMN IF NOT EXISTS final_start      TIMESTAMPTZ;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS final_end        TIMESTAMPTZ;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS discord_event_id BIGINT;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS choice           INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE events ADD COLUMN IF NOT EXISTS results_message_id BIGINT;

        CREATE TABLE IF NOT EXISTS event_participants (
            event_id  BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            user_id   BIGINT NOT NULL,
            PRIMARY KEY (event_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS slot_picks (
            event_id   BIGINT  NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            user_id    BIGINT  NOT NULL,
            slot_date  DATE    NOT NULL,
            hour       INTEGER NOT NULL,
            preferred  BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (event_id, user_id, slot_date, hour)
        );
        """)

    logger.info("Postgres schema initialized")

@asynccontextmanager
async def get_connection():
    async with pool.acquire() as conn:
        async with conn.transaction():
            yield conn

async def close_database():
    if pool:
        await pool.close()

async def add_event(title, channel_id, guild_id, message_id, count_members, start_timep, end_timep) -> int:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            INSERT INTO events (
                title,
                channel_id,
                guild_id,
                message_id,
                count_members,
                start_timep,
                end_timep
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            RETURNING id
            """,
            title,
            channel_id,
            guild_id,
            message_id,
            count_members,
            start_timep,
            end_timep
        )

async def add_join(event_id, user_id):
    async with get_connection() as conn:
        await conn.execute(
            """
            INSERT INTO event_joins (
                event_id, 
                user_id
            )
            VALUES ($1, $2)
            """,
            event_id,
            user_id
        )

async def add_rsvp(event_id, user_id, status):
    async with get_connection() as conn:
        await conn.execute(
            """
            INSERT INTO rsvp (event_id, user_id, status)
            VALUES ($1, $2, $3)
            """,
            event_id,
            user_id,
            status
            )

async def get_times(event_id: int):
    async with get_connection() as conn:
        row = await conn.fetchrow(
            """
            SELECT start_timep, end_timep
            FROM events
            WHERE id = $1
            """,
            event_id
        )

        if row is None:
            return None

        return row["start_timep"], row["end_timep"]

async def get_channel_message(event_id: int):
    async with get_connection() as conn:
        ch_msg = await conn.fetch(
            """
            SELECT channel_id, message_id
            FROM events
            WHERE id = $1
            """,
            event_id
        )
        return ch_msg

async def count_joins(event_id) -> int:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM event_joins
            WHERE event_id = $1
            """,
            event_id
        )

async def get_joins(event_id) -> list[int]:
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id
            FROM event_joins
            WHERE event_id = $1
            LIMIT 500
            """,
            event_id
        )
        return [row["user_id"] for row in rows]

async def get_message_id(event_id: int) -> int | None:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT message_id
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def get_channel_id(event_id: int) -> int | None:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT channel_id
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def get_not_submitted(event_id: int) -> list[int]:
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id
            FROM event_joins
            WHERE event_id = $1
              AND submitted = FALSE
            LIMIT 500
            """,
            event_id
        )
        return [row["user_id"] for row in rows]

async def count_members(event_id: int) -> int | None:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT count_members
            FROM events
            WHERE id=$1
            """,
            event_id
        )

async def get_title(event_id: int) -> str | None:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT title
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def get_start_timep(event_id: int) -> datetime:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT start_timep
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def get_end_timep(event_id: int) -> datetime | None:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT end_timep
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def user_in_event(event_id: int, user_id: int) -> bool:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1
                           FROM event_joins
                           WHERE event_id = $1
                             AND user_id = $2)
            """,
            event_id,
            user_id
        )

async def user_in_rsvp(event_id: int, user_id: int) -> bool:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1
                           FROM rsvp
                           WHERE event_id = $1 
                             AND user_id = $2
            )
            """,
            event_id,
            user_id
        )

async def change_rsvp(event_id: int, user_id: int, status: int):
    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE rsvp
            SET status = $1
            WHERE event_id = $2
              AND user_id = $3
            """,
            status,
            event_id,
            user_id
        )

async def get_rsvp(event_id: int, user_id: int) -> int:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT status
            FROM rsvp
            WHERE event_id = $1 
            AND user_id = $2
            """,
            event_id,
            user_id
        )

async def set_rsvp(event_id: int, user_id: int, status: int) -> bool:
    async with get_connection() as conn:
        change = await conn.fetchrow(
            """
            INSERT INTO rsvp (event_id, user_id, status)
            VALUES ($1, $2, $3)
            ON CONFLICT (event_id, user_id)
            DO UPDATE
                SET status = EXCLUDED.status
                WHERE rsvp.status IS DISTINCT FROM EXCLUDED.status
            RETURNING 1
            """,
            event_id,
            user_id,
            status
        )
        return change is not None

async def get_rsvp_users(event_id: int):
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, status
            FROM rsvp
            WHERE event_id = $1
            LIMIT 500
            """,
            event_id
        )
        return rows

async def count_status(event_id: int, status: int) -> int:
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM rsvp
            WHERE event_id = $1 
            AND status = $2
            """,
            event_id,
            status
        )

async def save_availability(event_id: int, user_id: int, weekday: int, start_date: datetime, raw_input: str, is_preferred: bool):
    TIME_RANGE_REGEX = re.compile(
        r"""
        (?P<start_hour>1[0-2]|0?[1-9]|2[0-3])
        (?::(?P<start_min>[0-5][0-9]))?
        \s*(?P<start_ampm>am|pm)?
        (?:
            \s*-\s*
            (?:
                (?P<end_hour>1[0-2]|0?[1-9]|2[0-3])
                (?::(?P<end_min>[0-5][0-9]))?
                \s*(?P<end_ampm>am|pm)?
            )?
        )?
        """,
        re.IGNORECASE | re.VERBOSE
    )

    MAX_RANGES_PER_DAY = 10
    matches = list(TIME_RANGE_REGEX.finditer(raw_input))[:MAX_RANGES_PER_DAY]
    for match in matches:
        start_time = to_minutes(
            match.group("start_hour"),
            match.group("start_min"),
            match.group("start_ampm")
        )

        end_exists = any(
            match.group(k) is not None
            for k in ("end_hour", "end_min", "end_ampm")
        )

        if not end_exists:
            end_time = to_minutes(11, 59, "pm")
        else:
            end_time = to_minutes(
                match.group("end_hour"),
                match.group("end_min"),
                match.group("end_ampm")
            )

        if end_time <= start_time:
            raise ValueError("End time must be after start time")

        async with get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO availability (event_id,
                                          user_id,
                                          weekday,
                                          start_date,
                                          start_time,
                                          end_time,
                                          is_preferred)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                event_id,
                user_id,
                weekday,
                start_date,
                start_time,
                end_time,
                is_preferred
            )

async def submit_availability(event_id: int, user_id: int) -> None:
    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE event_joins
            SET submitted = TRUE
            WHERE event_id = $1
              AND user_id = $2
            """,
            event_id,
            user_id
        )

async def get_count_members(event_id: int):
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT count_members
            FROM events
            WHERE id = $1
            """,
            event_id
        )

async def get_count_submits(event_id: int):
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            SELECT COUNT(*) 
            FROM event_joins 
            WHERE event_id = $1 AND submitted = TRUE
            """,
            event_id
        )

MAX_AVAILABILITY_ROWS = 10_000

async def find_overlaps(event_id: int, min_people: int):
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT weekday, start_date, start_time, end_time, is_preferred
            FROM availability
            WHERE event_id = $1
            LIMIT $2
            """,
            event_id,
            MAX_AVAILABILITY_ROWS
        )

    if len(rows) == MAX_AVAILABILITY_ROWS:
        logger.warning(
            "find_overlaps hit the row cap (%d) for event_id=%s — results may be incomplete",
            MAX_AVAILABILITY_ROWS, event_id
        )

    events = defaultdict(list)
    for weekday, start_date, start_time, end_time, is_preferred in rows:
        start_time = int(start_time)
        end_time = int(end_time)

        pref = 1 if is_preferred else 0
        events[weekday].append((start_time, +1, +pref, start_date))
        events[weekday].append((end_time, -1, -pref, start_date))

        logger.debug(
            "availability row — weekday=%s date=%s %s–%s preferred=%s",
            weekday, start_date,
            minutes_to_label(start_time), minutes_to_label(end_time),
            is_preferred
        )

    results = []

    for weekday, points in events.items():
        points.sort(key=lambda x: (x[0], x[1]))
        logger.debug("sweep points weekday=%s: %s", weekday, points)
        count = 0
        pref_count = 0
        for i in range(len(points) - 1):
            time, delta, pref_delta, start_date = points[i]
            count += delta  # apply change at boundary
            pref_count += pref_delta
            next_time = points[i + 1][0]

            if count >= min_people and time < next_time:
                results.append((weekday, time, next_time, count, pref_count, start_date))

    results.sort(key=lambda r: (r[3], r[4], r[0]), reverse=True)

    count_members = await get_count_members(event_id)
    threshold = 0.75 * int(count_members)
    min_threshold = math.floor(threshold)
    logger.debug("find_overlaps event_id=%s count_members=%s min_threshold=%s", event_id, count_members, min_threshold)

    for weekday, start, end, count, pref_count, start_date in results:
        if count >= min_threshold:
            logger.debug(
                "overlap — weekday=%s date=%s %s–%s people=%s preferred=%s",
                weekday, start_date,
                minutes_to_label(start), minutes_to_label(end),
                count, pref_count
            )
    return results


# ======================================================================
# In-channel picker (/schedule)
# ======================================================================

async def create_schedule_event(title, channel_id, guild_id, message_id, creator_id,
                                description, location, start_timep, end_timep,
                                day_start_hour, day_end_hour, participant_ids) -> int:
    async with get_connection() as conn:
        event_id = await conn.fetchval(
            """
            INSERT INTO events (title, channel_id, guild_id, message_id, count_members,
                                start_timep, end_timep, creator_id, description, location,
                                day_start_hour, day_end_hour, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, 'open')
            RETURNING id
            """,
            title, channel_id, guild_id, message_id, len(participant_ids),
            start_timep, end_timep, creator_id, description, location,
            day_start_hour, day_end_hour
        )
        await conn.executemany(
            "INSERT INTO event_participants (event_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            [(event_id, uid) for uid in participant_ids]
        )
        return event_id


async def get_event(event_id: int):
    async with get_connection() as conn:
        return await conn.fetchrow("SELECT * FROM events WHERE id = $1", event_id)


async def get_participants(event_id: int) -> list[int]:
    async with get_connection() as conn:
        rows = await conn.fetch(
            "SELECT user_id FROM event_participants WHERE event_id = $1 ORDER BY user_id",
            event_id
        )
        return [r["user_id"] for r in rows]


async def get_responders(event_id: int) -> list[int]:
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id FROM event_joins
            WHERE event_id = $1 AND submitted = TRUE
            ORDER BY joined_at
            """,
            event_id
        )
        return [r["user_id"] for r in rows]


async def get_user_picks(event_id: int, user_id: int) -> dict:
    """-> {(slot_date, hour): preferred}"""
    async with get_connection() as conn:
        rows = await conn.fetch(
            "SELECT slot_date, hour, preferred FROM slot_picks WHERE event_id = $1 AND user_id = $2",
            event_id, user_id
        )
        return {(r["slot_date"], r["hour"]): r["preferred"] for r in rows}


async def get_all_picks(event_id: int):
    async with get_connection() as conn:
        rows = await conn.fetch(
            "SELECT user_id, slot_date, hour, preferred FROM slot_picks WHERE event_id = $1",
            event_id
        )
        return [(r["user_id"], r["slot_date"], r["hour"], r["preferred"]) for r in rows]


async def save_user_picks(event_id: int, user_id: int, picks: dict) -> bool:
    """Replaces this user's picks and marks them as responded. False if the event already closed."""
    async with get_connection() as conn:
        status = await conn.fetchval("SELECT status FROM events WHERE id = $1 FOR UPDATE", event_id)
        if status != "open":
            return False
        await conn.execute(
            "DELETE FROM slot_picks WHERE event_id = $1 AND user_id = $2",
            event_id, user_id
        )
        if picks:
            await conn.executemany(
                """
                INSERT INTO slot_picks (event_id, user_id, slot_date, hour, preferred)
                VALUES ($1, $2, $3, $4, $5)
                """,
                [(event_id, user_id, d, h, bool(p)) for (d, h), p in picks.items()]
            )
        await conn.execute(
            """
            INSERT INTO event_joins (event_id, user_id, submitted)
            VALUES ($1, $2, TRUE)
            ON CONFLICT (event_id, user_id) DO UPDATE SET submitted = TRUE
            """,
            event_id, user_id
        )
        return True


async def close_event(event_id: int, final_start, final_end) -> bool:
    """Flips the event to final. Returns False if someone else already did (avoids double reveals)."""
    async with get_connection() as conn:
        changed = await conn.fetchval(
            """
            UPDATE events
            SET status = 'final', final_start = $2, final_end = $3
            WHERE id = $1 AND status = 'open'
            RETURNING id
            """,
            event_id, final_start, final_end
        )
        return changed is not None


async def claim_discord_event(event_id: int) -> bool:
    """Reserve the 'Add event' click so double clicks don't make two Discord events."""
    async with get_connection() as conn:
        changed = await conn.fetchval(
            "UPDATE events SET discord_event_id = 0 WHERE id = $1 AND discord_event_id IS NULL RETURNING id",
            event_id
        )
        return changed is not None


async def set_discord_event_id(event_id: int, discord_event_id: int | None):
    async with get_connection() as conn:
        await conn.execute(
            "UPDATE events SET discord_event_id = $2 WHERE id = $1",
            event_id, discord_event_id
        )


async def advance_choice(event_id: int, expected_choice: int, final_start, final_end) -> bool:
    """Moves to the next backup time. False if someone already rescheduled from this choice."""
    async with get_connection() as conn:
        changed = await conn.fetchval(
            """
            UPDATE events
            SET choice = choice + 1, final_start = $3, final_end = $4
            WHERE id = $1 AND status = 'final' AND choice = $2
            RETURNING id
            """,
            event_id, expected_choice, final_start, final_end
        )
        return changed is not None


async def set_results_message(event_id: int, message_id: int):
    """Remembers which message has the latest results, so reschedules know what to retire."""
    async with get_connection() as conn:
        await conn.execute(
            "UPDATE events SET results_message_id = $2 WHERE id = $1",
            event_id, message_id
        )
