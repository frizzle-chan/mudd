"""A world file that no image has ever seen, so it must really be parsed.

The bot reads .rec files by running recutils, and a missing or broken rec2csv,
or a wrong locale, would only show here and at the first sync.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import IMAGE, World, image_config, open_world, world_records
from fake_discord import CATEGORY, TEXT

CAVE = Path(__file__).with_name("cave.rec")
MOUNTED = "/e2e/cave.rec"


@pytest.fixture
def world() -> Iterator[World]:
    yield from open_world()


def test_a_new_world_file_is_parsed_by_recutils(world: World) -> None:
    # --world is an option of the bot, so it goes after the image's own command.
    command = json.loads(image_config("{{json .Config.Cmd}}"))
    world.start_bot(
        IMAGE,
        command=[*(command or []), "--world", MOUNTED],
        mounts={CAVE: MOUNTED},
    )
    assert world.health()["checks"]["world"]["detail"] == "2 rooms loaded"
    rooms = {r["Id"]: r["Description"] for r in world_records("Room", CAVE)}
    assert '»dry«, "warm", ¤ 5 — 洞窟' in rooms["cave-mouth"]
    categories = world.discord.channels(world.guild, type=CATEGORY)
    [zone] = [c for c in categories if c["name"] == "Höhle"]
    channels = world.discord.channels(world.guild, type=TEXT)
    topics = {c["name"]: c["topic"] for c in channels if c["parent_id"] == zone["id"]}
    assert topics == rooms

    player = world.discord.add_user("caver")
    world.discord.add_member(world.guild, player)
    mouth = world.room("cave-mouth")
    world.discord.wait_until(
        lambda: world.discord.can_view(player, mouth), what="the caver to arrive"
    )
    reply = world.discord.send_slash_command(
        "look", {"at": "lantern"}, user=player, channel=mouth
    )
    assert reply.content == "It says: »Лампа«, 100 % brass."
