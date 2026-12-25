"""What must survive a restart or an upgrade: players' rows and channels."""

from __future__ import annotations

from collections import Counter

from conftest import World
from fake_discord import Obj

# table: (columns that identify a row, which rows belong to players)
PLAYER_DATA = {
    "users": ("id", "true"),
    "user_inventory_forums": ("user_id", "true"),
    "user_skills": ("user_id, skill", "true"),
    "user_skills_channels": ("user_id", "true"),
    "entity_instances": ("id", "owner_id IS NOT NULL"),
    "currency_accounts": ("user_id", "true"),
    "currency_transactions": ("id", "true"),
    "currency_ledger": ("id", "true"),
    "room_visits": ("user_id, room_id", "true"),
    "races": ("id", "true"),
    "race_results": ("id", "true"),
    "bets": ("id", "true"),
}
# What each sync refreshes without anybody losing anything: a time stamp and a
# copy of the member's Discord nickname.
VOLATILE = {"updated_at", "display_name"}

type Rows = dict[tuple[str, str], Obj]
type Place = tuple[str, int, str | None]


def belongings(world: World) -> Rows:
    """Every row of player data, by table and key."""
    return {
        (table, str(row["key"])): {
            name: value for name, value in row["row"].items() if name not in VOLATILE
        }
        for table, (key, condition) in PLAYER_DATA.items()
        for row in world.rows(
            f"SELECT json_build_array({key})::text AS key, to_json(t) AS row"
            f" FROM {table} t WHERE {condition}"
        )
    }


def lost(before: Rows, after: Rows) -> list[str]:
    """Rows that are gone or changed. New rows and new columns are fine."""
    problems = []
    for key, row in before.items():
        if key not in after:
            problems.append(f"{key} is gone: {row}")
            continue
        for name, value in row.items():
            if after[key].get(name, "(no such column)") != value:
                problems.append(f"{key}.{name}: {value} became {after[key].get(name)}")
    return problems


def guild_layout(world: World) -> dict[str, Place]:
    """Every channel and thread in the guild, by id."""
    return {
        c["id"]: (c["name"], c["type"], c["parent_id"])
        for c in world.discord.channels(world.guild)
    }


def misplaced(before: dict[str, Place], after: dict[str, Place]) -> list[str]:
    """Channels that are gone, changed or there twice.

    New ones are fine: a member who joined between two syncs gets the skills
    channel at the next one.
    """
    changed = [
        f"{place} became {after.get(channel)}"
        for channel, place in before.items()
        if after.get(channel) != place
    ]
    twins = [f"{n}x {place}" for place, n in Counter(after.values()).items() if n > 1]
    return changed + twins
