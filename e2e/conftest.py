"""Fixtures for black-box tests of a mudd image.

The image gets what production gives it (environment variables, a Postgres, a
Discord) and is judged only by what players and operators can see: Discord,
/healthz and the database. Nothing here depends on what is inside the image.

Run through ``e2e/run``. The bot's own ``pytest`` run collects nothing here.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from container import Container, ContainerError, Harness, Publish, Runtime
from fake_discord import CATEGORY, FORUM, TEXT, VOICE, FakeDiscord, Obj, Reply
from recfile import read_records
from verify_live import ERROR_LINE

REPO = Path(__file__).resolve().parent.parent
WORLD_FILE = REPO / "data" / "worlds" / "mansion.rec"

IMAGE = os.environ.get("E2E_IMAGE", "")
# The upgrade scenario plays on this one first. :master is what was published,
# and so deployed, last.
BASELINE = os.environ.get("E2E_BASELINE_IMAGE") or "ghcr.io/frizzle-chan/mudd:master"
POSTGRES = os.environ.get("E2E_POSTGRES_IMAGE", "")  # set by e2e/run

HEALTH_PORT = 8080
STARTING_BALANCE = 1000
# Spawning pools are first filled on the second tick of a one-minute loop.
SPAWN_TIMEOUT = 100

if not IMAGE:  # then only what needs none: how verify-live reads a log
    collect_ignore = [
        path.name
        for path in Path(__file__).parent.glob("test_*.py")
        if path.name != "test_verify_live.py"
    ]


def pytest_report_header() -> list[str]:
    """Say what is tested; a moving tag of a registry is pulled anew first."""
    if not IMAGE:
        return []
    commit = os.environ.get("E2E_EXPECT_COMMIT") or (
        "whatever the image's own label says (--expect-commit SHA to be strict)"
    )
    return [
        f"image under test: {describe(IMAGE)}",
        f"commit: {commit}",
        f"upgraded from: {describe(BASELINE)}",
    ]


def describe(image: str) -> str:
    """Pull an image if its tag can move, and say what it is."""
    note = ""
    if "." in image.partition("/")[0] and "@" not in image:
        try:
            Runtime.detect()("pull", image, timeout=900)
        except ContainerError as error:
            note = f" (NOT REFRESHED, this copy may be old: {str(error)[-200:]})"
    template = "{{.Id}} {{.Architecture}}, created {{.Created}}"
    try:
        return f"{image} = {image_config(template, image)}{note}"
    except ContainerError as error:
        pytest.exit(f"there is no image {image}: {error}", returncode=2)


def world_records(kind: str, path: Path = WORLD_FILE) -> list[dict[str, str]]:
    return read_records(path.read_text(encoding="utf-8"), kind)


def image_config(template: str, image: str = IMAGE) -> str:
    """Something from an image's metadata, by a Go template."""
    runtime = Runtime.detect()
    inspect = ("image", "inspect", "--format", template, image)
    try:
        return runtime(*inspect)
    except ContainerError:  # not here yet
        runtime("pull", image)
        return runtime(*inspect)


def migration_files() -> list[str]:
    return sorted(path.name for path in (REPO / "migrations").glob("[0-9]*_*.sql"))


@dataclass
class World:
    """A fake guild and a real database, with verbs that read like playing."""

    harness: Harness
    guild: Obj
    db: Container
    bots: dict[str, Container] = field(default_factory=dict)
    judged: dict[str, int] = field(default_factory=dict)  # how much of each log

    @property
    def discord(self) -> FakeDiscord:
        return self.harness.discord

    # ------------------------------------------------------------- the bot

    def start_bot(self, image: str, name: str = "app", **kwargs: Any) -> Container:
        """Boot an image and wait until /healthz says that it serves players."""
        env = {
            "GUILD_ID": self.guild["id"],
            "DATABASE_URL": "postgresql://mudd:mudd@db:5432/mudd",
        }
        bot = self.harness.run_bot(image, env=env, name=name, **kwargs)
        self.bots[name] = bot
        bot.wait_http(HEALTH_PORT, "/healthz", timeout=180)
        self.discord.wait_idle(1)
        return bot

    def health(self, name: str = "app") -> Obj:
        body = self.bots[name].wait_http(HEALTH_PORT, "/healthz", timeout=60)
        return json.loads(body)

    # -------------------------------------------------------- the database

    def sql(self, query: str) -> str:
        """One query's bare output; fails if the query does."""
        psql = ("psql", "-U", "mudd", "-v", "ON_ERROR_STOP=1", "-tAc", query)
        return self.harness.sandbox.runtime("exec", self.db.name, *psql)

    def rows(self, query: str) -> list[Obj]:
        wrapped = f"SELECT coalesce(json_agg(q), '[]'::json) FROM ({query}) q"
        return json.loads(self.sql(wrapped))

    def balance(self, user: Obj) -> int:
        return int(
            self.sql(
                f"SELECT balance FROM currency_accounts WHERE user_id = {user['id']}"
            )
        )

    def location(self, user: Obj) -> str:
        return self.sql(f"SELECT current_room FROM users WHERE id = {user['id']}")

    # ------------------------------------------------------------- Discord

    def room(self, room_id: str) -> Obj:
        """The text channel of a room (voice channels share the name)."""
        [channel] = [
            c
            for c in self.discord.channels(self.guild, type=TEXT)
            if c["name"] == room_id
        ]
        return channel

    def rooms_seen_by(self, user: Obj, kind: int = TEXT) -> set[str]:
        zones = {
            c["id"]
            for c in self.discord.channels(self.guild, type=CATEGORY)
            if c["name"] in {z["Name"] for z in world_records("Zone")}
        }
        return {
            c["name"]
            for c in self.discord.channels(self.guild, type=kind)
            if c["parent_id"] in zones and self.discord.can_view(user, c)
        }

    def inventory(self, user: Obj) -> dict[str, Obj]:
        """The threads in the user's own inventory forum, by name."""
        name = f"{user['username']}-inventory"
        forums = self.discord.channels(self.guild, type=FORUM)
        [forum] = [c for c in forums if c["name"] == name]
        return {t["name"]: t for t in self.discord.threads(forum)}

    # ------------------------------------------------------------- playing

    def join(self, name: str, *roles: Obj) -> Obj:
        """Somebody new joins the guild and is given a place and a wallet."""
        user = self.discord.add_user(name)
        self.discord.add_member(self.guild, user, roles)

        def settled() -> bool:
            forums = self.discord.channels(self.guild, type=FORUM)
            return (
                self.discord.can_view(user, self.room("foyer"))
                and any(f["name"] == f"{name}-inventory" for f in forums)
                and {"Wallet", "Map"} <= set(self.inventory(user))
            )

        self.discord.wait_until(settled, what=f"{name} to be set up after joining")
        self.discord.wait_idle(0.5)
        return user

    def walk(self, user: Obj, *path: str) -> None:
        talkative = {
            r["Id"] for r in world_records("Room") if r.get("HasVoice") == "yes"
        }
        for destination in path:
            origin = self.room(self.location(user))
            reply = self.discord.send_slash_command(
                "move", {"destination": destination}, user=user, channel=origin
            )
            assert "You moved!" in reply.content, reply
            self.discord.wait_until(
                lambda room=destination: self.rooms_seen_by(user) == {room},
                what=f"only #{destination} to be visible",
            )
            voices = {destination} & talkative
            self.discord.wait_until(
                lambda voices=voices: self.rooms_seen_by(user, VOICE) == voices,
                what=f"the voice channels {voices or '{}'} to be visible",
            )
        self.discord.wait_idle(0.5)

    def things(self, user: Obj, typed: str = "", channel: Obj | None = None) -> Obj:
        """What /interact offers in the room (or thread): name to value."""
        choices = self.discord.autocomplete(
            "interact",
            "with",
            typed,
            user=user,
            channel=channel or self.room(self.location(user)),
            options={"action": "look"},
        )
        return {c["name"]: c["value"] for c in choices}

    def interact(
        self, user: Obj, target: str, action: str, channel: Obj | None = None
    ) -> Reply:
        """Use the one offered thing whose name contains ``target``."""
        found = [
            value
            for name, value in self.things(user, channel=channel).items()
            if target in name and not name.startswith("[Close")
        ]
        assert len(found) == 1, f"{len(found)} things are called {target!r}"
        return self.discord.send_slash_command(
            "interact",
            {"with": found[0], "action": action},
            user=user,
            channel=channel or self.room(self.location(user)),
        )

    def wait_for_thing(self, user: Obj, name: str) -> None:
        """Wait until a spawning pool has put the thing into the user's room."""
        self.discord.wait_until(
            lambda: any(name in thing for thing in self.things(user)),
            timeout=SPAWN_TIMEOUT,
            what=f"{name} to spawn",
        )


def open_world(*bots: str) -> Iterator[World]:
    """An empty guild and an empty database, for bots with these names."""
    publish = [Publish(HEALTH_PORT, name) for name in bots or ("app",)]
    with Harness(publish=publish) as harness:
        guild = harness.discord.add_guild("Mudd")
        harness.discord.add_channel(guild, "console")
        login = {"POSTGRES_USER": "mudd", "POSTGRES_PASSWORD": "mudd"}
        db = harness.sandbox.run(POSTGRES, name="db", env=login, memory="256m")
        db.wait_log(r"(?s)init process complete.*ready to accept connections")
        yield World(harness, guild, db)


@pytest.fixture(scope="session")
def world() -> Iterator[World]:
    """The image under test, on an empty database, shared by most scenarios.

    Each scenario brings its own players, so they do not depend on each other;
    test_restart.py stops the bot and therefore must come last.
    """
    for world in open_world():
        world.start_bot(IMAGE)
        yield world


@pytest.fixture(autouse=True)
def nothing_went_wrong(request: pytest.FixtureRequest) -> Iterator[None]:
    """After each scenario: no rejected API call and no error in the log.

    The bot catches and logs many failures that players only notice as
    something missing, so an error in the log is a failure here.
    """
    if "world" not in request.fixturenames:
        yield
        return
    world: World = request.getfixturevalue("world")
    for bot in world.bots.values():
        bot.assert_running()  # it may have died after the last scenario
    yield
    world.discord.wait_idle(0.5)
    problems = [new_errors(world, bot) for bot in world.bots.values()]
    try:
        world.discord.assert_clean()
    except AssertionError as error:
        problems.append(str(error))
    # What is reported here is no news in the next scenario.
    for seen in ("unknown_routes", "rejections", "crashes"):
        getattr(world.discord, seen).clear()
    assert not any(problems), "\n".join(filter(None, problems))


def new_errors(world: World, bot: Container) -> str:
    """The errors that the bot logged since the last scenario, with tracebacks."""
    logged = bot.logs()
    fresh = logged[world.judged.get(bot.alias, 0) :]
    world.judged[bot.alias] = len(logged)
    # Each entry starts at its level and ends before the next one's.
    entries = re.split(
        r"(?m)^(?=(?:DEBUG|INFO|WARNING|ERROR|CRITICAL):|\[\d{4}-)", fresh
    )
    bad = [e for e in entries if ERROR_LINE.match(e) or "Traceback (most rec" in e]
    return f"{bot.alias} logged errors:\n{''.join(bad)[:6000]}" if bad else ""


@pytest.fixture(scope="session")
def expected_commit() -> str:
    """What /healthz must report: told by --expect-commit, or by the label."""
    if told := os.environ.get("E2E_EXPECT_COMMIT"):
        return told
    label = image_config('{{index .Config.Labels "org.opencontainers.image.revision"}}')
    if not re.fullmatch(r"[0-9a-f]{40}", label):
        pytest.fail("the image has no revision label; pass --expect-commit SHA")
    return label
