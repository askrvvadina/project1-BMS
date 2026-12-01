"""Add staff session versions to an explicitly supplied SQLite database."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate(database_path: Path) -> dict[str, int]:
    database_path = database_path.resolve()
    if not database_path.is_file():
        raise ValueError(f"Database file does not exist: {database_path}")

    with closing(sqlite3.connect(database_path.as_uri() + "?mode=rw", uri=True, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(users)")}
        if not columns:
            raise ValueError("The users table does not exist.")
        added = "session_version" not in columns
        if added:
            connection.execute("ALTER TABLE users ADD COLUMN session_version VARCHAR(32) NOT NULL DEFAULT ''")
        elif columns["session_version"][2].upper() not in {"VARCHAR(32)", "TEXT"}:
            raise ValueError("The existing users.session_version column is incompatible.")
        initialized = connection.execute(
            "UPDATE users SET session_version = lower(hex(randomblob(16))) "
            "WHERE session_version IS NULL OR session_version = ''"
        ).rowcount
    return {"added_column": int(added), "initialized_accounts": initialized}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    print(migrate(parser.parse_args().database))
