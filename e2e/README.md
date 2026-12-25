# End-to-end tests

Two commands answer "does it work?" without anybody opening Discord.

## Before deploying: play on an image

```bash
e2e/run ghcr.io/frizzle-chan/mudd:master          # any image reference
e2e/run mudd:dev --expect-commit "$(git rev-parse HEAD)"
e2e/run mudd:dev -k race                          # further arguments go to pytest
```

This boots the image as a black box next to a real Postgres and a fake Discord
(`fake_discord.py`) in a network without internet access. Players join, look,
take, open, drop, walk, pay, trade, draw the map and bet on a race; the database
is migrated from nothing and from the image that production runs; the bot is
disconnected, restarted and stopped. It takes four to eight minutes and needs `uv`,
`openssl` and Docker or Podman, but no secrets. The first lines say which image
was tested; a moving tag such as `:master` is pulled anew.

- Run it from the checkout that the image was built from: the expected
  migrations, rooms and pictures come from the repository.
- `--baseline IMAGE` chooses what to upgrade from: a database that was played on
  with that image must survive. The default is `ghcr.io/frizzle-chan/mudd:master`,
  the last one published. An image older than its baseline can fail.
- `--expect-commit` replaces the image's `org.opencontainers.image.revision`
  label as the commit that `/healthz` and `/ping` must report.
- `E2E_ARTIFACTS=DIR` keeps the containers' logs. `E2E_CONTAINER_RUNTIME` picks
  the runtime.
- An error in the bot's log fails the scenario that caused it.
- The bot leaves out data files that it does not find without an error, so
  `test_boot.py` compares what it loaded with the checkout.
- All scenarios give the image the fake's CA instead of its own, except
  `test_trust_store.py`, which shows that its own CA certificates are found.
- `XFAIL test_sigterm…` is a known bug of the bot: it ignores SIGTERM. Once that
  is fixed, delete the `pytest.xfail` branch in `test_restart.py`.

The `e2e` job in `.github/workflows/ci.yaml` does this on arm64 and amd64 with the
very images that `publish` then pushes, and nothing is published unless it passes.
If it fails, the containers' logs are attached to the run.

## After deploying: check the live bot

```bash
e2e/verify-live --expect-sha "$(git rev-parse origin/master)" --wait 60
```

This waits for Flux to roll the commit out and then checks that the pod is ready
and runs that commit, `/healthz` is green, the rooms of the world file are
loaded, nothing restarted and the log has no errors. The pod has no readiness
probe, so a new one is watched until it has been up for three minutes. If
anything is wrong, it says what, or where the rollout is stuck, and exits with 1.
It only reads, and it never prints log messages, since they can quote players.
Needs `uv` and `kubectl` (or `KUBECTL=/path`) with access to the cluster. Say how
to reach it in `e2e/verify-live.local.env`, which git ignores and the command
reads as shell:

```bash
: "${KUBECONFIG:=$HOME/.kube/my-cluster.yaml}"
# If kubectl comes from aqua, a file that pins it:
AQUA_GLOBAL_CONFIG="${AQUA_GLOBAL_CONFIG:+$AQUA_GLOBAL_CONFIG:}$HOME/some/aqua.yaml"
```

Connection errors around a restart of Postgres are reported but excused; see
`explained()` in `verify_live.py`. `--since MIN` judges only recent log lines.

## What this cannot tell

- The fake is not Discord: limits or changes on Discord's side only show in the
  `smoke` job of `ci.yaml`, which uses a real test guild.
- Commands are not tried on the live bot. Bots cannot run each other's commands,
  and Discord forbids automating a user account.
- `/healthz` reports no schema version. It only answers once the migrations in
  the image have succeeded.
- Voice, fishing, combat and level-ups are not played through.
- The daily race is announced by the real clock; a run at that very minute can
  fail in the race scenario. Run it again.

## Maintenance

`container.py`, `fake_discord.py` and `gate.py` are vendored, identical copies of
a harness shared with frizzle-phone and fax.frizzle.lol: change them everywhere.
The dependencies are separate from the bot's (`e2e/pyproject.toml`,
`e2e/uv.lock`), and the images it uses are pinned in `e2e/run`. Neither Bazel nor
the bot's own `pytest` looks in here: `just e2e-check` lints this directory and
tests how `verify-live` reads a log.
