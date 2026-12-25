"""How verify-live reads a log. Needs neither an image nor the cluster."""

from __future__ import annotations

from datetime import datetime

from verify_live import explained, incidents, same_commit, tag_commit, when

LOG = """\
2026-12-24T04:52:09.000000001Z INFO:mudd.database:Applied 30 database migration(s)
2026-12-24T09:30:33.500000001Z ERROR:mudd.cogs.racing:Failed to poll
2026-12-24T09:30:33.500000002Z Traceback (most recent call last):
2026-12-24T09:30:33.500000003Z   File "/x.py", line 1, in f
2026-12-24T09:30:33.500000004Z asyncio.exceptions.CancelledError
2026-12-24T09:30:33.500000005Z 
2026-12-24T09:30:33.500000006Z The above exception was the direct cause of this:
2026-12-24T09:30:33.500000007Z 
2026-12-24T09:30:33.500000008Z Traceback (most recent call last):
2026-12-24T09:30:33.500000009Z   File "/x.py", line 2, in g
2026-12-24T09:30:33.500000010Z TimeoutError
2026-12-24T10:00:00.000000001Z ERROR:mudd.cogs.shop:Failed
2026-12-24T10:00:00.000000002Z Traceback (most recent call last):
2026-12-24T10:00:00.000000003Z   File "/x.py", line 3, in h
2026-12-24T10:00:00.000000004Z KeyError: 'private words'
"""
BOT = datetime.fromisoformat("2026-12-24T04:52:07Z")
POSTGRES = datetime.fromisoformat("2026-12-24T09:29:34Z")


def test_errors_are_grouped_without_their_messages() -> None:
    first, second = incidents(LOG)
    assert first.logger == "mudd.cogs.racing"
    assert first.exceptions == ["asyncio.exceptions.CancelledError", "TimeoutError"]
    assert second.exceptions == ["KeyError"]


def test_times_are_utc() -> None:
    assert f"{when('2026-12-24T03:30:33.123456789-06:00'):%H:%M}" == "09:30"


def test_only_a_postgres_restart_excuses_and_only_connection_errors() -> None:
    first, second = incidents(LOG)
    assert explained(first, BOT, POSTGRES)
    assert not explained(first, BOT, None)
    assert not explained(first, POSTGRES, BOT), "Postgres was there first"
    assert not explained(second, BOT, POSTGRES)
    second.at = first.at
    assert not explained(second, BOT, POSTGRES), "a KeyError is never excused"
    first.exceptions.clear()
    assert not explained(first, BOT, POSTGRES), "no exception, no explanation"


def test_commits_in_tags() -> None:
    image = "ghcr.io/frizzle-chan/mudd:20261126023157-2bd1c7d@sha256:abc"
    assert tag_commit(image) == "2bd1c7d"
    assert tag_commit("ghcr.io/frizzle-chan/mudd:master") == ""
    assert same_commit("2bd1c7d", "2bd1c7d64996ce071fc4266b8eae7030cb0fd44f")
    assert not same_commit("", "2bd1c7d")
