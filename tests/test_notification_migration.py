import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from migrations.phase11_notification_lifecycle import migrate


class NotificationMigrationTests(unittest.TestCase):
    def test_migration_preserves_legacy_state_and_only_deduplicates_active_typed_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "legacy notifications.sqlite"
            legacy = [
                (1, 7, "Resolved: Low stock alert [Product #1]: Legacy", 1, "2026-01-01"),
                (2, 7, "Low stock alert [BranchInventory #1]: Legacy", 0, "2026-01-02"),
                (3, 7, "Low stock alert [BranchInventory #1]: Legacy", 1, "2026-01-03"),
            ]
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "CREATE TABLE notifications (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                    "message TEXT NOT NULL, is_read BOOLEAN NOT NULL, created_at DATETIME NOT NULL)"
                )
                connection.executemany("INSERT INTO notifications VALUES (?, ?, ?, ?, ?)", legacy)
                connection.execute("CREATE TABLE business_data (id INTEGER PRIMARY KEY)")
                connection.execute("INSERT INTO business_data VALUES (1)")

            self.assertEqual(migrate(database), {"added_columns": 3})
            self.assertEqual(migrate(database), {"added_columns": 0})
            with closing(sqlite3.connect(database)) as connection, connection:
                rows = connection.execute("SELECT * FROM notifications ORDER BY id").fetchall()
                self.assertEqual(rows, [(*row, None, None, None) for row in legacy])
                self.assertEqual(connection.execute("SELECT id FROM business_data").fetchall(), [(1,)])
                statement = (
                    "INSERT INTO notifications (user_id, message, is_read, created_at, event_key, branch_id) "
                    "VALUES (?, 'Current alert', 0, '2026-02-01', 'low_stock:1:1', 1)"
                )
                connection.execute(statement, (7,))
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement, (7,))
                connection.execute(statement, (8,))
                connection.execute(
                    "UPDATE notifications SET resolved_at = '2026-02-02' WHERE user_id = 7 AND event_key IS NOT NULL"
                )
                connection.execute(statement, (7,))

    def test_migration_refuses_a_missing_database_or_notifications_table(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "missing.sqlite"
            with self.assertRaisesRegex(ValueError, "Database file does not exist"):
                migrate(database)
            self.assertFalse(database.exists())
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            with self.assertRaisesRegex(ValueError, "notifications table does not exist"):
                migrate(database)
