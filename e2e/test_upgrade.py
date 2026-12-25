"""The image under test takes over from the image that production runs."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from conftest import BASELINE, IMAGE, World, migration_files, open_world
from state import belongings, guild_layout, lost, misplaced


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    """A world in which only the old bot has run so far."""
    for world in open_world("old", "app"):
        world.start_bot(BASELINE, "old")
        yield world


def test_upgrade_keeps_what_players_own(world: World) -> None:
    keeper, friend = world.join("keeper"), world.join("friend")
    foyer = world.room("foyer")
    world.wait_for_thing(keeper, "Handwritten Note")
    world.interact(keeper, "Handwritten Note", "take")
    world.discord.send_slash_command(
        "pay", {"to": friend["id"], "amount": 300}, user=keeper, channel=foyer
    )
    world.walk(keeper, "gallery")
    world.discord.wait_idle(2)
    before, layout = belongings(world), guild_layout(world)
    history = world.rows("SELECT * FROM schema_migrations ORDER BY version")
    tables = {table for table, _ in before}
    assert {"users", "entity_instances", "currency_ledger", "user_skills"} <= tables
    world.bots["old"].stop()

    world.start_bot(IMAGE)
    world.discord.wait_idle(2)

    problems = lost(before, belongings(world))
    assert not problems
    problems = misplaced(layout, guild_layout(world))
    assert not problems
    applied = world.rows("SELECT * FROM schema_migrations ORDER BY version")
    assert applied[: len(history)] == history, "old migrations ran again"
    assert [row["filename"] for row in applied] == migration_files()

    # And the players go on where they were, with what they had.
    assert world.rooms_seen_by(keeper) == {"gallery"}
    assert world.balance(keeper) == 700
    assert world.balance(friend) == 1300
    [thread] = [t for name, t in world.inventory(keeper).items() if "Note" in name]
    dropped = world.interact(keeper, "Note", "drop", channel=thread)
    assert "successfully experimented" in dropped.content
    world.discord.wait_until(
        lambda: any("Note" in name for name in world.things(keeper)),
        what="the note to lie in the gallery",
    )
