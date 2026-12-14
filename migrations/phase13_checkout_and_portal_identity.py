"""Add portal account identities and checkout replay fields to an existing SQLite DB."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate(database_path: Path) -> dict[str, int]:
    path = database_path.resolve()
    if not path.is_file():
        raise ValueError(f"Database file does not exist: {path}")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        added = 0
        for table, fields in (
            ("customers", (("portal_session_version", "VARCHAR(32) NOT NULL DEFAULT ''"),)),
            ("sales", (("checkout_operation_id", "VARCHAR(36)"), ("checkout_fingerprint", "VARCHAR(64)"),
                       ("checkout_result", "JSON"))),
        ):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if "id" not in columns:
                raise ValueError(f"The existing {table} table was not found or has an unexpected schema.")
            for field, sql_type in fields:
                if field not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} {sql_type}")
                    added += 1
        initialized = conn.execute(
            "UPDATE customers SET portal_session_version = lower(hex(randomblob(16))) "
            "WHERE portal_session_version IS NULL OR portal_session_version = ''"
        ).rowcount
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_customers_portal_session_version ON customers (portal_session_version)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sales_checkout_operation ON sales (checkout_operation_id)")
    return {"added_columns": added, "initialized_customers": initialized}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    print(migrate(parser.parse_args().database))
