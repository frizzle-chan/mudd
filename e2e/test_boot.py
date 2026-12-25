"""An empty database and an empty guild become a playable world."""

from __future__ import annotations

import re
from datetime import datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from conftest import REPO, World, migration_files, world_records
from fake_discord import CATEGORY, FORUM, TEXT, VOICE

# option name -> (Discord's type number, required, has autocomplete)
STRING, INTEGER = 3, 4
COMMANDS = {
    "bet": {"horse": (STRING, True, True), "amount": (INTEGER, True, False)},
    "buy": {"item": (STRING, True, True)},
    "interact": {"with": (STRING, True, True), "action": (STRING, True, False)},
    "look": {"at": (STRING, True, True)},
    "map": {},
    "move": {"destination": (STRING, True, True)},
    "pay": {"to": (STRING, True, True), "amount": (INTEGER, True, False)},
    "ping": {},
    "sell": {"item": (STRING, True, True)},
}


def test_every_migration_ran(world: World) -> None:
    applied = world.rows("SELECT filename FROM schema_migrations ORDER BY version")
    assert [row["filename"] for row in applied] == migration_files(), (
        "the image does not contain exactly this checkout's migrations "
        "(run the harness from the checkout that the image was built from)"
    )


def test_healthz_is_green_and_names_the_commit(
    world: World, expected_commit: str
) -> None:
    health = world.health()
    assert health["status"] == "ok"
    assert set(health["checks"]) == {"discord", "guild", "database", "world"}
    assert all(check["ok"] for check in health["checks"].values())
    rooms = len(world_records("Room"))
    assert health["checks"]["world"]["detail"] == f"{rooms} rooms loaded"
    assert world.guild["id"] in health["checks"]["guild"]["detail"]
    assert health["commit"] == expected_commit


def test_the_world_file_became_channels(world: World) -> None:
    channels = world.discord.channels(world.guild)
    zones = {z["Id"]: z["Name"] for z in world_records("Zone")}
    categories = {c["id"]: c["name"] for c in channels if c["type"] == CATEGORY}
    expected_text, expected_voice = {}, set()
    for room in world_records("Room"):
        # The topic is the room's description, line breaks included.
        expected_text[room["Id"]] = (zones[room["Zone"]], room["Description"])
        if room.get("HasVoice") == "yes":
            expected_voice.add((room["Id"], zones[room["Zone"]]))
    in_zones = [c for c in channels if categories.get(c["parent_id"]) in zones.values()]
    text = {
        c["name"]: (categories[c["parent_id"]], c["topic"])
        for c in in_zones
        if c["type"] == TEXT
    }
    assert len(expected_text) > 10
    assert text == expected_text
    voice = {
        (c["name"], categories[c["parent_id"]]) for c in in_zones if c["type"] == VOICE
    }
    assert voice == expected_voice


def test_the_other_data_files_are_complete(world: World) -> None:
    """The bot leaves out what it does not find, at most with a warning."""
    verbs = {(row["verb"], row["action"]) for row in world.rows("SELECT * FROM verbs")}
    assert verbs == {
        (line.strip().lower(), path.stem)
        for path in (REPO / "data" / "verbs").glob("*.txt")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }, "the verbs are not those of data/verbs"

    kinds = ("profile", "race", "victory")
    hashes = ", ".join(f"encode(sha256({k}_image), 'hex') AS {k}" for k in kinds)
    horses = REPO / "data" / "horses"
    assert {
        f"{row['id']}_{kind}.png": row[kind]
        for row in world.rows(f"SELECT id, {hashes} FROM horses")
        for kind in kinds
    } == {
        path.name: sha256(path.read_bytes()).hexdigest()
        for path in horses.glob("*_*.png")
    }, "the horses or their pictures are not those of data/horses"

    # Everything that the world file says about its things, pools and shops
    handlers = [
        f"On{path.stem[3:].title()}" for path in (REPO / "data/verbs").iterdir()
    ]
    descriptions = ["DescriptionShort", "DescriptionLong"]
    for table, kind, fields in (
        ("entities", "Entity", ["Name", *descriptions, *handlers]),
        ("spawning_pools", "SpawningPool", ["Room", "TagQuery"]),
        ("shops", "Shop", ["Name", "PreferredTag", "RestockTag"]),
    ):
        columns = {f: re.sub(r"(?<=[a-z])(?=[A-Z])", "_", f).lower() for f in fields}
        expected = {
            record["Id"]: {column: record.get(f) for f, column in columns.items()}
            for record in world_records(kind)
        }
        assert len(expected) > 1
        loaded = {
            row["id"]: {column: row[column] for column in columns.values()}
            for row in world.rows(f"SELECT * FROM {table}")
        }
        assert loaded == expected, f"{table} are not those of the world file"


def test_existing_members_get_their_belongings(world: World) -> None:
    # The guild's owner was there before the bot was.
    forums = [c["name"] for c in world.discord.channels(world.guild, type=FORUM)]
    assert "mudd-owner-inventory" in forums
    assert world.discord.channel(world.guild, "mudd-owner-skills")
    roles = {role["name"] for role in world.discord.roles(world.guild)}
    assert {"Expert", "Veteran", "Hero", "Legend"} <= roles
    [event] = world.discord.scheduled_events(world.guild)
    assert event["name"] == "Daily Horse Race"
    # Ten minutes before 4:20 pm, by this computer's time zone data.
    start = datetime.fromisoformat(event["scheduled_start_time"])
    there = start.astimezone(ZoneInfo("America/Chicago"))
    assert f"{there:%H:%M}" == "16:10", "the image has wrong time zone data"


def test_the_log_can_be_judged(world: World) -> None:
    """Every scenario looks for errors in the log, so its format must be known."""
    assert re.search(r"(?m)^INFO:mudd\.\w+", world.bots["app"].logs()), (
        "no line like INFO:mudd.…: adapt ERROR_LINE and OTHER_LINE in verify_live.py"
    )


def test_command_list(world: World) -> None:
    registered = {
        name: {
            o["name"]: (o["type"], bool(o.get("required")), bool(o.get("autocomplete")))
            for o in command["options"] or []
        }
        for name, command in world.discord.commands(world.guild).items()
    }
    assert registered == COMMANDS
    assert world.discord.commands() == {}, "global copies would show up twice"
