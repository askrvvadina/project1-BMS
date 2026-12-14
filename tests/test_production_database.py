import os
import runpy
import secrets
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from werkzeug.security import check_password_hash

from app import db
from migrations.phase14_performance_indexes import INDEXES, migrate
from migrations.phase15_ai_chat_history import migrate as migrate_chat_history
from scripts.database_admin import copy_database, initialize, upgrade, verify


class ProductionDatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="bms deployment tests ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "isolated.sqlite"
        self.env = {
            "BMS_ENV": "production",
            "BMS_PUBLIC_BASE_URL": "https://bms.example.test",
            "BMS_SECRET_KEY": secrets.token_urlsafe(48),
            "BMS_DATABASE_URI": f"sqlite:///{self.database.as_posix()}",
            "BMS_SESSION_COOKIE_SECURE": "true",
            "FLASK_DEBUG": "1",
        }
        self.environment = patch.dict(os.environ, self.env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        initialize(self.database)

    def test_fresh_production_schema_and_admin_provisioning(self):
        application = runpy.run_module("wsgi")["app"]
        with closing(sqlite3.connect(self.database)) as connection:
            sqlite_default = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        with application.app_context():
            self.addCleanup(db.engine.dispose)
            self.assertEqual(db.session.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one(), sqlite_default)
        self.assertFalse(application.debug)
        self.assertTrue(application.config["SESSION_COOKIE_SECURE"])
        self.assertTrue(application.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(application.config["SESSION_COOKIE_SAMESITE"], "Lax")
        client = application.test_client()
        self.assertEqual(client.get("/login", base_url="https://untrusted.example.test").status_code, 400)
        self.assertEqual(client.get("/login", base_url=self.env["BMS_PUBLIC_BASE_URL"]).status_code, 200)

        password = secrets.token_urlsafe(24)
        result = application.test_cli_runner().invoke(
            args=["create-admin"], input=f"admin\nadmin@example.test\n{password}\n{password}\n",
        )
        self.assertEqual(result.exit_code, 0, result.exception)
        self.assertNotIn(password, result.output)
        with closing(sqlite3.connect(self.database)) as connection:
            stored_hash, role = connection.execute("SELECT password_hash, role FROM users").fetchone()
            self.assertEqual(connection.execute("SELECT action, actor_role FROM audit_logs").fetchone(),
                             ("user_created", "console"))
            indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue(check_password_hash(stored_hash, password))
        self.assertEqual(role, "admin")
        self.assertTrue({index for index, _, _ in INDEXES} <= indexes)
        verify(self.database)

    def test_production_entry_point_rejects_missing_database_and_weak_secret(self):
        with patch.dict(os.environ, {"BMS_DATABASE_URI": "sqlite:///relative.sqlite"}):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                runpy.run_module("wsgi")
        with patch.dict(os.environ, {"BMS_SECRET_KEY": "unsafe"}):
            with self.assertRaisesRegex(ValueError, "strong"):
                runpy.run_module("wsgi")

    def test_upgrade_from_phase12_preserves_rows_and_is_idempotent_for_indexes(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO branches (id, name, address, status) VALUES (1, 'Test branch', 'A', 'active')")
            connection.execute("INSERT INTO customers (id, name, registration_date, portal_session_version) "
                               "VALUES (1, 'Test customer', '2026-12-01', 'legacy')")
            connection.execute("INSERT INTO sales (id, customer_id, branch_id, total_amount, payment_method, created_at) "
                               "VALUES (1, 1, 1, 123.45, 'cash', '2026-12-01 12:00:00')")
            for index, _, _ in INDEXES:
                connection.execute(f"DROP INDEX {index}")
            connection.execute("DROP INDEX uq_sales_checkout_operation")
            connection.execute("DROP INDEX uq_customers_portal_session_version")
            connection.execute("ALTER TABLE customers DROP COLUMN portal_session_version")
            for column in ("checkout_operation_id", "checkout_fingerprint", "checkout_result"):
                connection.execute(f"ALTER TABLE sales DROP COLUMN {column}")

        upgrade(self.database, 12)
        migrate(self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            sale = connection.execute("SELECT customer_id, total_amount, checkout_operation_id FROM sales").fetchone()
            self.assertEqual(sale, (1, 123.45, None))
            self.assertEqual(connection.execute("SELECT length(portal_session_version) FROM customers").fetchone(), (32,))
            for index, _, columns in INDEXES:
                actual_columns = [row[2] for row in connection.execute(f"PRAGMA index_info({index})")]
                self.assertEqual(actual_columns, columns.split(", "))

    def test_backup_and_restore_include_committed_wal_and_refuse_overwrites(self):
        backup = self.root / "backup.sqlite"
        restored = self.root / "restored.sqlite"
        with closing(sqlite3.connect(self.database)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO branches (name, address, status) VALUES ('Before snapshot', 'A', 'active')")
            writer.commit()
            self.assertTrue(self.database.with_name(self.database.name + "-wal").stat().st_size > 0)
            copy_database(self.database, backup)
            writer.execute("INSERT INTO branches (name, address, status) VALUES ('After snapshot', 'B', 'active')")
            writer.commit()
        copy_database(backup, restored)
        with self.assertRaises(FileExistsError):
            copy_database(self.database, restored)
        with self.assertRaises(FileExistsError):
            initialize(restored)
        verify(restored)
        with closing(sqlite3.connect(restored)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM branches").fetchall(), [("Before snapshot",)])

    def test_phase15_creates_chat_tables_and_is_repeatable(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DROP TABLE ai_messages")
            connection.execute("DROP TABLE ai_conversations")
            connection.execute("INSERT INTO branches (name, address, status) VALUES ('Existing branch', 'A', 'active')")
        upgrade(self.database, 14)
        migrate_chat_history(self.database)
        verify(self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT name FROM branches").fetchall(), [("Existing branch",)])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM ai_conversations").fetchone(), (0,))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM ai_messages").fetchone(), (0,))

    def test_verify_reports_foreign_key_violations_with_enforcement_off(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("INSERT INTO sales (branch_id, total_amount, payment_method, created_at) "
                               "VALUES (777, 1, 'cash', '2026-12-01 12:00:00')")
        with self.assertRaisesRegex(ValueError, "Foreign key check failed.*sales"):
            verify(self.database)
        backup = self.root / "invalid-backup.sqlite"
        with self.assertRaises(ValueError):
            copy_database(self.database, backup)
        self.assertFalse(backup.exists())
