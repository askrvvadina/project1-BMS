"""Add notification lifecycle fields to an explicitly supplied SQLite database."""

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
        columns = {row[1] for row in connection.execute("PRAGMA table_info(notifications)")}
        if not columns:
            raise ValueError("The notifications table does not exist.")
        added = 0
        for name, sql_type in (("event_key", "VARCHAR(80)"), ("branch_id", "INTEGER"), ("resolved_at", "DATETIME")):
            if name not in columns:
                connection.execute(f"ALTER TABLE notifications ADD COLUMN {name} {sql_type}")
                added += 1
        # Legacy rows keep their text and read state. A missing event key means
        # their stock-alert lifecycle cannot be established reliably.
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_active_event_recipient "
            "ON notifications (user_id, event_key) WHERE event_key IS NOT NULL AND resolved_at IS NULL"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_notifications_user_created ON notifications (user_id, created_at, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_notifications_user_unread ON notifications (user_id, is_read)"
        )
    return {"added_columns": added}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    print(migrate(parser.parse_args().database))
