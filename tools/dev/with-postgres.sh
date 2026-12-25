#!/usr/bin/env bash
# Run a command with a PostgreSQL server for it to use, and remove that after:
#   tools/dev/with-postgres.sh bazel test //...
# DB_HOST and DB_PORT say where it is. With DB_HOST set already (the devcontainer
# and CI have a server), it only runs the command. Needs podman or docker.
set -euo pipefail

if [[ -n ${DB_HOST:-} ]]; then
    exec "$@"
fi

# Keep in step with .github/workflows/ci.yaml and .devcontainer/docker-compose.yml.
image=docker.io/library/postgres:18.1@sha256:1090bc3a8ccfb0b55f78a494d76f8d603434f7e4553543d6e807bc7bd6bbd17f

runtime=${CONTAINER_RUNTIME:-}
for candidate in podman docker; do
    [[ -n $runtime ]] || ! command -v "$candidate" > /dev/null || runtime=$candidate
done
[[ -n $runtime ]] || { echo "with-postgres: needs podman or docker, or DB_HOST" >&2; exit 1; }

container=$("$runtime" run --detach --rm --name "mudd-test-postgres-$$" \
    --publish 127.0.0.1::5432 \
    --env POSTGRES_USER=mudd --env POSTGRES_PASSWORD=mudd --env POSTGRES_DB=mudd \
    "$image" -c fsync=off)
trap '"$runtime" rm --force "$container" > /dev/null' EXIT

# -h: over TCP, which only the real server answers, not the one that initdb runs.
for _ in {1..60}; do
    ! "$runtime" exec "$container" pg_isready -q -h 127.0.0.1 -U mudd || break
    sleep 1
done
"$runtime" exec "$container" pg_isready -q -h 127.0.0.1 -U mudd

address=$("$runtime" port "$container" 5432/tcp | head -n 1)
export DB_HOST=127.0.0.1 DB_PORT=${address##*:}
"$@"
