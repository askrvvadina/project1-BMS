"""Initialize, upgrade, verify, back up or restore an explicitly selected SQLite file."""

import argparse
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from importlib import import_module
from pathlib import Path

from sqlalchemy.engine import URL


MIGRATIONS = (
    "phase1_branch_inventory",
    "phase2_pos_schema",
    "phase3_customer_phone_unique",
    "phase4_loyalty_ledger",
    "phase5_guest_loyalty_claims",
    "phase6_customer_portal",
    "phase7_loyalty_redemption",
    "phase8_expense_management",
    "phase9_branch_sales_targets",
    "phase10_staff_session_version",
    "phase11_notification_lifecycle",
    "phase12_audit_log",
    "phase13_checkout_and_portal_identity",
    "phase14_performance_indexes",
    "phase15_ai_chat_history",
)


def open_read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def check_database(connection):
    integrity = connection.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        raise ValueError("SQLite integrity check failed.")
    violations = Counter(row[0] for row in connection.execute("PRAGMA foreign_key_check"))
    if violations:
        tables = ", ".join(f"{table}: {count}" for table, count in sorted(violations.items()))
        raise ValueError(f"Foreign key check failed ({tables}).")


def verify(path):
    with closing(open_read_only(path)) as connection:
        check_database(connection)


@contextmanager
def new_database_file(path):
    # Exclusive creation also prevents replacing an existing symlink or backup.
    with path.open("xb"):
        pass
    try:
        yield
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def initialize(path):
    from app import create_app, db

    app = create_app({"SQLALCHEMY_DATABASE_URI": URL.create("sqlite", database=str(path.resolve()))})
    with new_database_file(path), app.app_context():
        try:
            db.create_all()
        finally:
            db.engine.dispose()
        verify(path)


def upgrade(path, from_phase):
    verify(path)
    for name in MIGRATIONS[from_phase:]:
        import_module(f"migrations.{name}").migrate(path)
        print(f"Applied {name}")
    verify(path)


def copy_database(source, destination):
    with closing(open_read_only(source)) as original, new_database_file(destination):
        with closing(sqlite3.connect(destination, timeout=30)) as copied:
            original.backup(copied, pages=256, sleep=0.05)
            check_database(copied)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "upgrade", "verify", "backup", "restore"):
        subcommand = commands.add_parser(command)
        subcommand.add_argument("database", type=Path, help="SQLite source path (destination for init)")
        if command in {"backup", "restore"}:
            subcommand.add_argument("destination", type=Path, help="New destination file")
        if command == "upgrade":
            subcommand.add_argument("--from-phase", required=True, type=int, choices=range(len(MIGRATIONS) + 1),
                                    help="Last phase already applied, or 0 for the original schema")
    args = parser.parse_args()
    try:
        if args.command == "init":
            initialize(args.database)
        elif args.command == "upgrade":
            upgrade(args.database, args.from_phase)
        elif args.command == "verify":
            verify(args.database)
        else:
            copy_database(args.database, args.destination)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(f"{args.command}: SQLite integrity and foreign key checks passed.")


if __name__ == "__main__":
    main()
