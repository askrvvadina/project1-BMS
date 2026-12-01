"""Add audit metadata and indexes to an explicitly supplied SQLite database."""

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
        columns = {row[1] for row in connection.execute("PRAGMA table_info(audit_logs)")}
        if not {"id", "user_id", "action", "object_type", "object_id", "created_at"}.issubset(columns):
            raise ValueError("The existing audit_logs table was not found or has an unexpected schema.")

        added = 0
        for name, sql_type in (
            ("actor_user_id", "INTEGER"), ("actor_name", "VARCHAR(80)"), ("actor_role", "VARCHAR(20)"),
            ("branch_id", "INTEGER"), ("description", "VARCHAR(255)"),
            ("before_values", "JSON"), ("after_values", "JSON"),
        ):
            if name not in columns:
                connection.execute(f"ALTER TABLE audit_logs ADD COLUMN {name} {sql_type}")
                added += 1

        for suffix, fields in (
            ("created", "created_at, id"), ("actor_created", "actor_user_id, created_at, id"),
            ("action_created", "action, created_at, id"), ("branch_created", "branch_id, created_at, id"),
        ):
            connection.execute(f"CREATE INDEX IF NOT EXISTS ix_audit_logs_{suffix} ON audit_logs ({fields})")
    return {"added_columns": added}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    print(migrate(parser.parse_args().database))
