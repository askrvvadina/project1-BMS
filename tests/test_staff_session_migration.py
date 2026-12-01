import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from migrations.phase10_staff_session_version import migrate


class StaffSessionMigrationTests(unittest.TestCase):
    def test_migration_preserves_existing_data_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture name.sqlite"
            staff = [(1, "manager", "original-hash-1", 1), (2, "employee", "original-hash-2", 0)]
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, role TEXT, password_hash TEXT, is_active INTEGER)"
                )
                connection.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", staff)
                connection.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id))")
                connection.execute("INSERT INTO sales VALUES (20, 1)")

            self.assertEqual(migrate(database), {"added_column": 1, "initialized_accounts": 2})
            with closing(sqlite3.connect(database)) as connection:
                rows = connection.execute("SELECT * FROM users ORDER BY id").fetchall()
                self.assertEqual([row[:4] for row in rows], staff)
                self.assertEqual(connection.execute("SELECT * FROM sales").fetchall(), [(20, 1)])
                versions = [row[4] for row in rows]
                self.assertEqual(len(set(versions)), 2)
                for version in versions:
                    self.assertRegex(version, "^[a-f0-9]{32}$")
            self.assertEqual(migrate(database), {"added_column": 0, "initialized_accounts": 0})
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT * FROM users ORDER BY id").fetchall(), rows)

    def test_migration_requires_an_existing_database_with_staff_records_table(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.sqlite"
            with self.assertRaisesRegex(ValueError, "does not exist"):
                migrate(path)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY)")
            with self.assertRaisesRegex(ValueError, "users table"):
                migrate(path)
