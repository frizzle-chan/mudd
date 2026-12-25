# MUDD: Multi User Dungeon (Discord)

[![codecov](https://codecov.io/github/frizzle-chan/mudd/graph/badge.svg?token=JM8BYHR8I4)](https://codecov.io/github/frizzle-chan/mudd)

## Commands

- `/ping` - Check bot latency
- `/look` - View the current room's description and entities
- `/look at:<entity>` - Examine a specific entity in the room
- `/move <destination>` - Move to another room (exits listed in current room's topic)
- `/interact with:<entity> action:<verb>` - Interact with an entity (e.g., smash, touch, take)
- `/pay to:<player> amount:<number>` - Give currency to another player in the same room

## Health checks

The bot serves `GET /healthz` on port 8080 (override with `HEALTH_PORT`). It
returns 200 once the Discord gateway is connected, the whitelisted guild is
reachable, the database answers, and the initial world sync has loaded rooms —
otherwise 503 with a JSON body naming the failing check:

```console
$ curl -s localhost:8080/healthz | jq
{
  "status": "ok",
  "commit": "9f2c1ab...",
  "checks": {
    "discord":  { "ok": true, "detail": "connected as mudd#0001, heartbeat 42ms" },
    "guild":    { "ok": true, "detail": "The Mansion (123456789)" },
    "database": { "ok": true, "detail": "connection pool responsive" },
    "world":    { "ok": true, "detail": "78 rooms loaded" }
  }
}
```

CI boots the built image against a real Postgres and Discord guild to confirm it
comes up healthy before publishing it. See `CLAUDE.md` for the required
`SMOKE_DISCORD_TOKEN` / `SMOKE_GUILD_ID` secrets.

## End-to-end tests

Nobody has to try the bot by hand ([details](e2e/README.md)):

```sh
just e2e                 # build the image and play on it, some five minutes
e2e/run <image>          # the same for any image
git fetch && e2e/verify-live --expect-sha "$(git rev-parse origin/master)" --wait 60
                         # after a merge: wait for the deployment and check it
```

`e2e/run` plays the game against a fake Discord and a real Postgres, and upgrades
a database from the image that is deployed now. CI does so for every image before
publishing it. `e2e/verify-live` only reads from the cluster. Not covered: limits
and changes on Discord's side (only CI's boot in a real guild meets those),
commands on the live bot, and voice, fishing, combat and level-ups.

## Building

Bazel builds, tests and publishes everything. It, uv and just are pinned in
`aqua.yaml`: `aqua install` ([aqua](https://aquaproj.github.io/)). It also needs
a C compiler (on a Mac, `xcode-select --install`).

```sh
just test                  # all tests and linters; starts PostgreSQL in podman/docker
bazel run //:image.load    # the image, into podman/docker as mudd:dev
tools/ci/smoke-image.sh    # load it and check the parts that e2e/run doesn't
```

`just test` is `tools/dev/with-postgres.sh bazel test //...`. With a server of
your own (user, password and database `mudd`), set `DB_HOST` and `DB_PORT`.
Without any, `//:integration_test` fails; no test is ever skipped.

For quick use `uv run` works too (`uv run pytest`, `uv run ruff check .`). The
devcontainer has the programs and the font that takes. Elsewhere, point to
Bazel's:

```sh
bazel build //third_party/recutils:all @unifontex//file
export PATH="$(bazel info bazel-bin)/third_party/recutils:$PATH"
export UNIFONTEX_PATH="$(bazel info output_base)/external/+http_file+unifontex/file/unifontex.ttf"
tools/dev/with-postgres.sh uv run pytest
```

### Dependencies

Nothing less than 24 hours old is used; `tools/ci/check-cooldown.py` checks
every pin but the GitHub Actions, for which Dependabot waits a week.

- Python packages: edit `pyproject.toml`, then `uv lock` (`uv lock --upgrade` for
  updates). Bazel reads `uv.lock`. A package that the code imports also goes in
  `deps` in `BUILD.bazel`.
- Python itself: the release in `MODULE.bazel`, with `.python-version`.
- The image's base, `tools/images/python/apko.yaml` ([Wolfi](https://wolfi.dev)
  packages), and the devcontainer's packages: `tools/ci/refresh-wolfi-locks.sh`.
  A weekly workflow opens a pull request with it; press "Approve workflows to
  run" there (or close and reopen it) to start CI.
- GNU recutils, which Wolfi doesn't have: `third_party/recutils` compiles the
  release named in `MODULE.bazel`.
- Bazel (`.bazelversion`) and its modules (`MODULE.bazel`): by hand.

### Image

`ghcr.io/frizzle-chan/mudd`, for linux/amd64 and linux/arm64, built from
`//:image`. GitHub Actions pushes it from `master` once everything passed. The
commit it was built from is in `/app/.commit_sha` and `/healthz`.
