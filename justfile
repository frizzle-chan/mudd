default: lint format types entities horses verbs squawk vulture

# All checks but those of e2e/, with a PostgreSQL container if DB_HOST names no server
test:
    tools/dev/with-postgres.sh bazel test //...

# Only pytest, on this machine's recutils and font
testq:
    uv run pytest -qx --tb=line

# Load the production image into podman/docker as mudd:dev
image:
    bazel run //:image.load

# Load it with the commit in it, and play the game on it; see e2e/README.md
e2e *args:
    bazel run --config=release //:image.load
    e2e/run mudd:dev --expect-commit "$(git rev-parse HEAD)" {{args}}

# Lint the end-to-end tests, which aren't in Bazel, and test their log reader
e2e-check:
    uv run --locked ruff check e2e
    uv run --locked ruff format --check e2e
    uv run --locked ty check e2e
    uv run --locked vulture e2e/*.py
    uv run --locked --project e2e pytest e2e

# Run tests and generate HTML coverage report in htmlcov/
coverage:
    uv run pytest --cov-report=html

lint:
    uv run ruff check .

format:
    uv run ruff format .

types:
    uv run ty check

ralph prompt_file="prompt.local.md":
    if [ ! -f {{prompt_file}} ]; then echo "{{prompt_file}} not found"; exit 1; fi
    claude --permission-mode acceptEdits '/ralph-loop:ralph-loop "execute @{{prompt_file}} and output <promise>FIN</promise> when done." --max-iterations 5 --completion-promise FIN'

entities:
    #!/usr/bin/env bash
    set -euo pipefail
    for file in data/worlds/*.rec; do
        recfix --check "$file"
        uv run scripts/validate_world.py "$file"
    done

horses:
    cat data/horses/*.rec | recfix --check
    uv run scripts/validate_horses.py

verbs:
    uv run scripts/validate_verbs.py

squawk:
    uv run squawk migrations/*.sql

vulture:
    uv run vulture

# Generate room map from mansion.rec
map:
    uv run scripts/generate_room_map.py data/worlds/mansion.rec > data/worlds/mansion-map.mmd

devcontainer:
    gh auth login --with-token < .github-token.txt

# Reset dev database (drops and recreates schema, runs migrations)
resetdb:
    psql postgresql://mudd:mudd@db:5432/mudd -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"

migratedb:
    uv run python -c "import asyncio; from mudd.database import init_database; asyncio.run(init_database())"

# Simulate a horse race against the dev database
race:
    rm -rf .tasks/race
    mkdir -p .tasks/race
    ./scripts/simulate_race.py --render=.tasks/race

# Optimize images from img-src/ to img-dist/
images:
    uv run scripts/optimize_images.py

# Print table of contents for mansion.rec with live line numbers
toc:
    grep -n '@index:' data/worlds/mansion.rec | sed 's/# @index://' | column -t -s:

