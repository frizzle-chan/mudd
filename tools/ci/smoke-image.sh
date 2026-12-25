#!/usr/bin/env bash
# Check the parts of the image that neither `bazel test` nor e2e/run reaches.
# Needs docker or podman, and the internet (HTTPS). Never logs in to Discord.
#
#   tools/ci/smoke-image.sh           # build and load //:image, and check that
#   tools/ci/smoke-image.sh <image>   # check a loaded one, built from HEAD with
#                                     # --config=release
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
docker=$(command -v docker || command -v podman)
image=${1:-mudd:dev}
name=mudd-smoke-$$
trap '"$docker" rm -f "$name" >/dev/null 2>&1 || true' EXIT

commit=unknown
if [[ $# -gt 0 ]]; then commit=$(git rev-parse HEAD); else bazel run //:image.load; fi

echo "--- without settings it says which is missing, and exits 1"
status=0
out=$("$docker" run --rm "$image" 2>&1) || status=$?
echo "$out" | tail -n 1
[[ $status == 1 && $out == *"KeyError: 'GUILD_ID'" ]]

echo "--- the pieces the bot needs work, on a read-only root"
"$docker" run --rm -i --read-only -e TZ=America/Chicago \
    --entrypoint python "$image" - "$commit" <<'PY'
import ctypes
import locale
import os
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

import discord
from PIL import ImageFont

from mudd.database import MIGRATIONS_DIR, _discover_migrations
from mudd.loaders import horse_loader, verb_loader, zone_loader
from mudd.map.rendering import generate_map_image
from mudd.rendering.chrome import native_font
from mudd.version import get_git_commit

assert sys.version_info[:2] == (3, 15), sys.version
assert (os.getuid(), os.getgid(), os.getcwd()) == (1000, 1000, "/app")
[commit] = sys.argv[1:]
assert get_git_commit() == commit == Path("/app/.commit_sha").read_text().strip()
print("commit", commit)

assert locale.setlocale(locale.LC_ALL, "") == "en_US.UTF-8"
assert locale.localeconv()["thousands_sep"] == ","
assert datetime(2026, 7, 1).astimezone().tzname() == "CDT"

libraries = [p for p in Path("/app/bot.runfiles").rglob("*.so*") if p.is_file()]
for library in libraries:
    ctypes.CDLL(str(library))
print(len(libraries), "native libraries load; discord.py", discord.__version__)

world = Path("/app/bot.runfiles/_main/data/worlds/mansion.rec")
rooms = zone_loader.load_rooms_from_rec(world)
assert zone_loader.get_default_room(rooms) == "foyer"
print(
    len(zone_loader.load_zones_from_rec(world)), "zones,", len(rooms), "rooms,",
    len(zone_loader.load_entities_from_rec(world)), "entities,",
    len(horse_loader.load_horses_from_rec()), "horses,",
    len(verb_loader.load_verb_files()), "verb lists,",
    len(_discover_migrations()), "migrations",
)  # fmt: skip
assert verb_loader.load_verb_files() and _discover_migrations(), MIGRATIONS_DIR
subprocess.run(["recfix", "--check", world], check=True)
ids = subprocess.run(
    ["recsel", "-t", "Room", "-P", "Id", world], check=True, capture_output=True
)
assert set(ids.stdout.decode().split()) == {room.id for room in rooms}

# Without its font the bot would quietly draw with Pillow's default one.
font = native_font()
assert isinstance(font, ImageFont.FreeTypeFont), font
assert "UnifontEx" in font.getname()[0], font.getname()
assert generate_map_image({"foyer"})

request = urllib.request.Request(
    "https://discord.com/api/v10/gateway", headers={"User-Agent": "DiscordBot (smoke)"}
)
print(urllib.request.urlopen(request, timeout=20).read().decode().strip())
PY

echo "--- Python is process 1 and stops on SIGINT"
# 192.0.2.1 leads nowhere (RFC 5737), so the bot sits waiting for Discord.
"$docker" run -d --name "$name" --add-host discord.com:192.0.2.1 \
    -e DISCORD_TOKEN=x -e GUILD_ID=1 "$image" >/dev/null
sleep 5
"$docker" exec "$name" sh -c 'readlink /proc/1/exe; tr "\0" " " < /proc/1/cmdline; echo; cat mudd.pid; echo'
[[ $("$docker" exec "$name" readlink /proc/1/exe) == */python3* ]]
[[ $("$docker" exec "$name" cat /app/mudd.pid) == 1 ]]
"$docker" kill -s INT "$name" >/dev/null
for _ in $(seq 10); do
    [[ $("$docker" inspect -f '{{.State.Running}}' "$name") == false ]] && break
    sleep 1
done
"$docker" logs "$name" 2>&1 | tail -n 3
[[ $("$docker" inspect -f '{{.State.Running}}' "$name") == false ]]
echo "smoke test passed"
