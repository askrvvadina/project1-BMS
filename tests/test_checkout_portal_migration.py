import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from migrations.phase13_checkout_and_portal_identity import migrate


class CheckoutPortalMigrationTests(unittest.TestCase):
    def test_migration_preserves_records_and_enforces_unique_identity_and_operation(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "bms.db"
            with self.assertRaises(ValueError):
                migrate(database)
            self.assertFalse(database.exists())
            with closing(sqlite3.connect(database)) as conn:
                conn.executescript("""
                    CREATE TABLE customers (id INTEGER PRIMARY KEY, password_hash TEXT);
                    INSERT INTO customers VALUES (1, 'fixture-hash'), (2, NULL);
                    CREATE TABLE sales (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), total_amount NUMERIC);
                    INSERT INTO sales VALUES (1, 1, 125.50), (2, NULL, 50);
                    CREATE TABLE loyalty (id INTEGER PRIMARY KEY, sale_id INTEGER REFERENCES sales(id), points INTEGER);
                    INSERT INTO loyalty VALUES (1, 1, 1);
                """)
            self.assertEqual(migrate(database), {"added_columns": 4, "initialized_customers": 2})
            with closing(sqlite3.connect(database)) as conn, conn:
                before = conn.execute("SELECT * FROM customers ORDER BY id").fetchall()
                self.assertEqual([row[:2] for row in before], [(1, "fixture-hash"), (2, None)])
                self.assertEqual(len({row[2] for row in before}), 2)
                for _, _, version in before:
                    self.assertRegex(version, r"^[0-9a-f]{32}$")
                self.assertEqual(conn.execute("SELECT * FROM sales ORDER BY id").fetchall(), [
                    (1, 1, 125.5, None, None, None), (2, None, 50, None, None, None),
                ])
                self.assertEqual(conn.execute("SELECT * FROM loyalty").fetchall(), [(1, 1, 1)])
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE customers SET portal_session_version = ? WHERE id = 2", (before[0][2],))
                conn.execute("UPDATE sales SET checkout_operation_id = 'test-key' WHERE id = 1")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE sales SET checkout_operation_id = 'test-key' WHERE id = 2")
            self.assertEqual(migrate(database), {"added_columns": 0, "initialized_customers": 0})
            with closing(sqlite3.connect(database)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM customers ORDER BY id").fetchall(), before)
                self.assertEqual(conn.execute("SELECT checkout_operation_id FROM sales ORDER BY id").fetchall(), [("test-key",), (None,)])
