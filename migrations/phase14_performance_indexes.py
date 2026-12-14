"""Add SQLite indexes for measured report, sale-item and POS queries."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


INDEXES = (
    ("ix_sales_created_at", "sales", "created_at, id, total_amount, discount"),
    ("ix_sales_branch_created_at", "sales", "branch_id, created_at, id, total_amount, discount"),
    ("ix_sale_items_sale_id", "sale_items", "sale_id"),
    ("ix_expenses_date", "expenses", "date"),
    ("ix_expenses_branch_date", "expenses", "branch_id, date"),
    ("ix_customers_name", "customers", "name"),
)


def migrate(database_path: Path):
    uri = database_path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        for index, table, columns in INDEXES:
            connection.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({columns})")
        for table in dict.fromkeys(table for _, table, _ in INDEXES):
            connection.execute(f"ANALYZE {table}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    migrate(parser.parse_args().database)
