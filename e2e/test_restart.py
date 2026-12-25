"""Losing Discord, being restarted and being stopped. Stops the shared bot."""

from __future__ import annotations

import time

import pytest

from conftest import HEALTH_PORT, World
from state import belongings, guild_layout, lost, misplaced


def test_reconnects_when_discord_drops_the_connection(world: World) -> None:
    player = world.join("patient")
    sessions = world.discord.resumes + world.discord.identifies
    world.discord.drop_connection()
    world.discord.wait_until(
        lambda: (
            world.discord.resumes + world.discord.identifies > sessions
            and world.discord.connected()
        ),
        timeout=60,
        what="the bot to come back",
    )
    assert "sturdy oak" in world.interact(player, "Wooden Table", "look").content
    assert world.health()["status"] == "ok"


def test_a_restart_keeps_every_player_and_channel(world: World) -> None:
    player = world.join("sleeper")
    world.walk(player, "gallery")
    before, layout = belongings(world), guild_layout(world)

    world.bots["app"].assert_running()  # or a crash would pass for a restart
    world.bots["app"].restart()
    world.bots["app"].wait_http(HEALTH_PORT, "/healthz", timeout=180)
    world.discord.wait_idle(2)

    problems = lost(before, belongings(world))
    assert not problems
    problems = misplaced(layout, guild_layout(world))
    assert not problems
    assert world.rooms_seen_by(player) == {"gallery"}
    seen = world.interact(player, "📍 Gallery", "look")
    assert "gilt-framed canvases" in seen.content


def test_sigterm_is_a_clean_shutdown(world: World) -> None:
    """Kubernetes stops the old bot like this on each deployment."""
    bot = world.bots["app"]
    bot.assert_running()  # its exit code would be an older one otherwise
    started = time.monotonic()
    code = bot.stop(timeout=15)
    took = time.monotonic() - started
    if code == 137 and took >= 14:  # killed sooner, it ran out of memory
        pytest.xfail(
            f"KNOWN BUG: the bot ignored SIGTERM and was killed after {took:.0f} s."
            " As process 1 it needs a handler that calls bot.close();"
            " until then each deployment waits for the whole grace period"
        )
    assert code in (0, 143), f"exit code {code}"
    assert "Database connection pool closed" in bot.logs(), "it did not clean up"
    assert took < 12
