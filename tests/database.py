"""Where the tests' PostgreSQL server is."""

from __future__ import annotations

import os


def dsn(database: str = "mudd") -> str:
    """Address of a database on it (DB_HOST and DB_PORT, as in the devcontainer)."""
    host = os.environ.get("DB_HOST", "db")
    port = os.environ.get("DB_PORT", "5432")
    return f"postgresql://mudd:mudd@{host}:{port}/{database}"
