import sqlite3
import unittest
from uuid import uuid4
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app import create_app, db
from app.audit import add_audit
from app.models import (
    AuditLog, Branch, BranchInventory, BranchSalesTarget, Category, Employee, Expense,
    ExpenseCategory, InventoryTransaction, Notification, Product, Sale, User,
)
from migrations.phase12_audit_log import migrate
from staff_session import set_staff_session, staff_form_token


class AuditLogTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "audit-tests", "SQLALCHEMY_DATABASE_URI": "sqlite://",
            "ENVIRONMENT": "development", "PUBLIC_BASE_URL": None,
        })
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
            main = Branch(name="Main branch", address="Fixture")
            other = Branch(name="Other branch", address="Fixture")
            category = Category(name="Test products")
            expense_category = ExpenseCategory(name="Test costs")
            users = [User(username=role, email=f"{role}@example.test", password_hash="fixture-hash", role=role)
                     for role in ("admin", "manager", "employee")]
            db.session.add_all([main, other, category, expense_category, *users])
            db.session.flush()
            employee = Employee(full_name="Cashier", position="Cashier", branch_id=main.id, hire_date=date(2026, 1, 1))
            product = Product(name="Test product", sku="P1", category_id=category.id, branch_id=main.id,
                              purchase_price=10, selling_price=20)
            db.session.add_all([employee, product])
            db.session.flush()
            users[2].employee_id = employee.id
            stock = BranchInventory(branch_id=main.id, product_id=product.id, stock_quantity=6, minimum_stock=2)
            db.session.add(stock)
            db.session.flush()
            self.ids = {user.role: user.id for user in users}
            self.main, self.other, self.product, self.stock = main.id, other.id, product.id, stock.id
            self.category, self.expense_category = category.id, expense_category.id
            db.session.commit()
        self.admin = self.client_for("admin")
        self.manager = self.client_for("manager")
        self.employee = self.client_for("employee")

    def client_for(self, role):
        client = self.app.test_client()
        set_staff_session(self.app, client, self.ids[role])
        return client

    def events(self):
        with self.app.app_context():
            return AuditLog.query.order_by(AuditLog.id).all()

    def test_admin_only_access_and_structured_security_events(self):
        self.assertIn("Журнал действий", self.admin.get("/audit-log").get_data(as_text=True))
        with self.assertLogs(self.app.logger, "WARNING") as logs:
            self.assertEqual(self.manager.get("/audit-log?token=private-query").status_code, 403)
            self.assertEqual(self.employee.get("/audit-log").status_code, 403)
            self.assertEqual(self.employee.get("/audit-log", json={}).status_code, 403)
            anonymous = self.app.test_client()
            self.assertEqual(anonymous.get("/audit-log").headers["Location"], "/login")
            token = staff_form_token(anonymous)
            anonymous.post("/login", data={"csrf_token": token, "identifier": "private-identifier", "password": "private-password"})
        self.assertNotIn("Журнал действий", self.manager.get("/profile").get_data(as_text=True))
        self.assertNotIn("Журнал действий", self.employee.get("/profile").get_data(as_text=True))
        self.assertEqual([record.security_event for record in logs.records],
                         ["access_denied"] * 4 + ["authentication_failed"])
        self.assertEqual(logs.records[0].security_actor_id, self.ids["manager"])
        self.assertEqual(logs.records[0].security_endpoint, "audit_log")
        self.assertNotIn("private-", " ".join(logs.output))
        self.assertNotIn(token, " ".join(logs.output))
        self.assertEqual(self.events(), [])

    def test_dashboard_recent_actions_are_newest_first_and_scoped(self):
        with self.app.app_context():
            manager = db.session.get(User, self.ids["manager"])
            manager.employee = Employee(full_name="Assigned manager", position="Manager", branch_id=self.main,
                                        hire_date=date(2026, 1, 1))
            records = []
            for index in range(7):
                actor_id = self.ids["employee"] if index == 4 else self.ids["manager"]
                records.append(AuditLog(user_id=actor_id, actor_user_id=actor_id, actor_name=f"Staff-{index}",
                                        action="sale_completed", object_type="sale", branch_id=self.main,
                                        description=f"Test action {index}", created_at=datetime(2026, 11, 24, 18)))
            records.extend([
                AuditLog(user_id=manager.id, action="sale_completed", object_type="sale", branch_id=self.other,
                         description="Other branch sale marker", created_at=datetime(2026, 11, 25, 3)),
                AuditLog(user_id=manager.id, action="user_created", object_type="user", branch_id=self.main,
                         description="Restricted staff marker", created_at=datetime(2026, 11, 25, 3)),
            ])
            db.session.add_all(records)
            db.session.commit()

        def widget(client, **filters):
            response = client.get("/", query_string=filters)
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True).split('<section class="panel-card activity-panel">')[1].split("</section>")[0]

        admin = widget(self.admin, branch_id=self.main)
        self.assertIn(f'href="/audit-log?branch_id={self.main}"', admin)
        self.assertIn("Restricted staff marker", admin)
        self.assertNotIn("Test action 2", admin)
        self.assertLess(admin.index("Test action 6"), admin.index("Test action 5"))
        self.assertEqual(admin.count("<tr>"), 6)
        manager = widget(self.manager)
        self.assertIn("Test action 2", manager)
        self.assertNotIn("Other branch sale marker", manager)
        self.assertNotIn("Restricted staff marker", manager)
        self.assertNotIn("Показать все", manager)
        self.assertIn("Main branch", manager)
        self.assertIn("25.11.2026 00:00", manager)
        employee = widget(self.employee, branch_id=self.other)
        self.assertIn("Test action 4", employee)
        self.assertNotIn("Test action 6", employee)
        self.assertNotIn("Показать все", employee)
        self.assertEqual(len(self.events()), 9)

    def test_dashboard_low_stock_links_to_filtered_inventory_without_writes(self):
        with self.app.app_context():
            db.session.get(BranchInventory, self.stock).stock_quantity = 0
            high = Product(name="High stock marker", sku="P2", category_id=self.category, branch_id=self.main,
                           purchase_price=1, selling_price=2)
            db.session.add(BranchInventory(branch_id=self.main, product=high, stock_quantity=10, minimum_stock=2))
            db.session.commit()
        dashboard = self.admin.get(f"/?branch_id={self.main}").get_data(as_text=True)
        self.assertIn(f'href="/inventory?branch_id={self.main}&amp;low_stock=1#inventory-stock"', dashboard)
        self.assertIn("<td>Test product</td><td>Main branch</td><td>0</td><td>2</td>", dashboard)
        filtered = self.manager.get(f"/inventory?branch_id={self.main}&low_stock=1").get_data(as_text=True)
        filtered = filtered.split('inventory-stock-panel')[1].split("</section>")[0]
        self.assertIn("Test product", filtered)
        self.assertNotIn("High stock marker", filtered)
        employee = self.employee.get("/").get_data(as_text=True)
        self.assertIn("<td>Test product</td>", employee)
        self.assertNotIn("Проверить", employee)
        self.assertEqual(self.employee.get("/inventory?low_stock=1").status_code, 403)
        with self.app.app_context():
            self.assertEqual(Notification.query.count(), 0)
            self.assertEqual(AuditLog.query.count(), 0)

    def test_audit_date_filter_uses_half_open_bishkek_day(self):
        with self.app.app_context():
            for label, timestamp in (
                ("Previous day marker", datetime(2026, 11, 24, 17, 59, 59, 999999)),
                ("Start of day marker", datetime(2026, 11, 24, 18)),
                ("End of day marker", datetime(2026, 11, 25, 17, 59, 59, 999999)),
                ("Next day marker", datetime(2026, 11, 25, 18)),
            ):
                db.session.add(AuditLog(user_id=self.ids["admin"], action="sale_completed", object_type="sale",
                                        description=label, created_at=timestamp))
            db.session.flush()
            # Older SQLite records may omit the fractional-second suffix.
            db.session.execute(db.text("UPDATE audit_logs SET created_at = substr(created_at, 1, 19) "
                                       "WHERE description IN ('Start of day marker', 'Next day marker')"))
            db.session.commit()
        html = self.admin.get("/audit-log?date_from=2026-11-25&date_to=2026-11-25").get_data(as_text=True)
        self.assertIn("Start of day marker", html)
        self.assertIn("End of day marker", html)
        self.assertNotIn("Previous day marker", html)
        self.assertNotIn("Next day marker", html)
        self.assertIn("25.11.2026 00:00:00", html)
        self.assertIn("25.11.2026 23:59:59", html)
        self.assertIn("Дата и время (Бишкек)", html)

    def test_provisioning_activation_role_changes_and_actor_history(self):
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=["create-admin", "--role", "manager", "--actor-id", str(self.ids["admin"])],
                               input="New manager\nprivate-email@example.test\nprivate-password\nprivate-password\n")
        self.assertEqual(result.exit_code, 0, result.output)
        provisioned, = self.events()
        self.assertEqual(provisioned.action, "user_created")
        self.assertEqual(provisioned.after_values, {"role": "manager", "is_active": True})
        self.assertNotIn("private-", str(provisioned.after_values))
        user_id = provisioned.object_id
        for _ in range(2):
            self.assertEqual(self.admin.post(f"/users/{user_id}/toggle-active").status_code, 302)
        args = ["set-staff-role", str(user_id), "employee", "--actor-id"]
        self.assertNotEqual(runner.invoke(args=[*args, str(self.ids["manager"])]).exit_code, 0)
        self.assertEqual(runner.invoke(args=[*args, str(self.ids["admin"])]).exit_code, 0)
        self.assertEqual(runner.invoke(args=[*args, str(self.ids["admin"])]).exit_code, 0)
        created, disabled, enabled, changed = self.events()
        self.assertEqual((disabled.action, disabled.before_values, disabled.after_values),
                         ("user_deactivated", {"is_active": True}, {"is_active": False}))
        self.assertEqual(enabled.action, "user_activated")
        self.assertEqual((changed.action, changed.before_values, changed.after_values),
                         ("user_role_changed", {"role": "manager"}, {"role": "employee"}))
        console = runner.invoke(args=["create-admin"],
                                input="Second admin\nsecond@example.test\nprivate-password\nprivate-password\n")
        self.assertEqual(console.exit_code, 0, console.output)
        bootstrap = self.events()[-1]
        self.assertIsNone(bootstrap.actor_user_id)
        self.assertEqual(bootstrap.actor_role, "console")

        with self.app.app_context():
            actor = db.session.get(User, self.ids["admin"])
            actor.username = "Renamed admin"
            db.session.commit()
            db.session.delete(actor)
            db.session.commit()
        for entry in self.events()[:4]:
            self.assertEqual((entry.actor_user_id, entry.actor_name, entry.actor_role),
                             (self.ids["admin"], "admin", "admin"))
        reader = self.app.test_client()
        set_staff_session(self.app, reader, bootstrap.object_id)
        history = reader.get(f"/audit-log?user_id={self.ids['admin']}").get_data(as_text=True)
        self.assertIn(f"admin #{self.ids['admin']}", history)
        self.assertNotIn("Renamed admin", history)

    def test_branch_employee_and_target_events(self):
        branch_form = {"name": "New branch", "address": "private-address", "phone": "private-phone", "status": "active"}
        self.assertEqual(self.admin.post("/branches/create", data=branch_form).status_code, 302)
        branch_id = self.events()[0].object_id
        self.assertEqual(self.admin.post(f"/branches/{branch_id}/edit", data={**branch_form, "status": "inactive"}).status_code, 302)
        employee_form = {"full_name": "Private Employee", "position": "Cashier", "email": "private@example.test",
                         "hire_date": "2026-01-01", "status": "active", "branch_id": self.main}
        self.assertEqual(self.manager.post("/employees/create", data=employee_form).status_code, 302)
        employee_id = self.events()[-1].object_id
        self.assertEqual(self.manager.post(f"/employees/{employee_id}/edit", data={**employee_form, "branch_id": self.other}).status_code, 302)
        self.assertEqual(self.admin.post(f"/branch-analytics/{self.main}/targets", data={"daily_target": "1234.50"}).status_code, 302)
        created, updated, employed, moved, target = self.events()
        self.assertEqual((created.action, created.branch_id), ("branch_created", branch_id))
        self.assertEqual((updated.action, updated.before_values, updated.after_values),
                         ("branch_updated", {"status": "active"}, {"status": "inactive"}))
        self.assertEqual((employed.action, employed.actor_user_id, employed.branch_id),
                         ("employee_created", self.ids["manager"], self.main))
        self.assertEqual((moved.action, moved.branch_id, moved.before_values, moved.after_values),
                         ("employee_branch_changed", self.other, {"branch_id": self.main}, {"branch_id": self.other}))
        self.assertEqual((target.action, target.branch_id, target.before_values, target.after_values),
                         ("branch_target_changed", self.main, {"daily_target": "15000.00"}, {"daily_target": "1234.50"}))
        for entry in self.events():
            self.assertNotIn("private", str(entry.before_values).lower() + str(entry.after_values).lower())

    def test_product_inventory_completed_sale_and_expenses(self):
        stock_fields = {"branch_id": self.main, "product_id": self.product}
        for data in (
            {**stock_fields, "action": "movement", "transaction_type": "stock_in", "quantity": 2},
            {**stock_fields, "action": "threshold", "minimum_stock": 4},
            {**stock_fields, "action": "assign", "branch_id": self.other, "initial_stock": 1, "minimum_stock": 3},
        ):
            self.assertEqual(self.manager.post("/inventory", data=data).status_code, 302)
        self.assertEqual(self.employee.post("/sales/checkout", json={
            "operation_id": str(uuid4()),
            "branch_id": self.other, "payment_method": "cash", "items": [{"product_id": self.product, "quantity": 1}],
        }).status_code, 201)
        form = {"name": "New product", "sku": "P2", "branch_id": self.main, "category_id": self.category,
                "purchase_price": "6.10", "selling_price": "7.50", "stock_quantity": 3, "minimum_stock": 0}
        self.assertEqual(self.manager.post("/products/create", data=form).status_code, 302)
        product_id = self.events()[-1].object_id
        self.assertEqual(self.manager.post(f"/products/{product_id}/edit", data={**form, "selling_price": "8.25"}).status_code, 302)
        with self.app.app_context():
            # Use a legacy product without an inventory assignment for the existing deletion path.
            disposable = Product(name="Disposable", sku="P3", category_id=self.category, branch_id=self.main,
                                 purchase_price=1, selling_price=2)
            db.session.add(disposable)
            db.session.flush()
            disposable_id = disposable.id
            db.session.commit()
        self.assertEqual(self.manager.post(f"/products/{disposable_id}/delete").status_code, 302)
        expense = {"date": "2026-11-25", "amount": "12.50", "description": "private-expense-note",
                   "branch_id": self.main, "category_id": self.expense_category}
        response = self.manager.post("/expenses/new", data=expense)
        expense_id = int(response.headers["Location"].rsplit("/", 1)[-1])
        self.assertEqual(self.manager.post(f"/expenses/{expense_id}/edit", data={**expense, "amount": "14.70"}).status_code, 302)
        self.assertEqual(self.manager.post(f"/expenses/{expense_id}/delete").status_code, 302)

        movement, threshold, assignment, sale, created, updated, deleted, cost, cost_edit, cost_delete = self.events()
        self.assertEqual(movement.before_values, {"stock_quantity": 6})
        self.assertEqual(movement.after_values, {"stock_quantity": 8, "quantity": 2, "product_id": self.product})
        self.assertEqual((threshold.action, threshold.before_values), ("inventory_threshold_changed", {"minimum_stock": 2}))
        self.assertEqual((assignment.action, assignment.branch_id), ("inventory_assigned", self.other))
        self.assertEqual((sale.action, sale.actor_role, sale.branch_id), ("sale_completed", "employee", self.main))
        self.assertEqual(sale.after_values, {"amount_paid": "20.00", "total_amount": "20.00", "item_count": 1})
        self.assertEqual((created.action, updated.action, deleted.action), ("product_created", "product_updated", "product_deleted"))
        self.assertEqual(updated.before_values["selling_price"], "7.50")
        self.assertEqual(updated.after_values["selling_price"], "8.25")
        self.assertEqual([entry.action for entry in (cost, cost_edit, cost_delete)], ["expense_created", "expense_updated", "expense_deleted"])
        self.assertEqual(cost_edit.before_values["amount"], "12.50")
        self.assertEqual(cost_delete.before_values["amount"], "14.70")
        self.assertNotIn("private-expense-note", self.admin.get("/audit-log").get_data(as_text=True))

    def test_failed_operations_and_audit_flush_rollback(self):
        def reject_audit(mapper, connection, entry):
            raise OperationalError("test audit insert", (), Exception("injected"))

        with self.app.app_context():
            event.listen(AuditLog, "before_insert", reject_audit)
        try:
            with self.assertLogs(self.app.logger, "ERROR"):
                self.assertEqual(self.manager.post("/inventory", data={
                    "branch_id": self.main, "product_id": self.product, "action": "movement",
                    "transaction_type": "stock_in", "quantity": 1,
                }).status_code, 302)
            with self.assertLogs(self.app.logger, "INFO"):
                self.assertEqual(self.employee.post("/sales/checkout", json={
                    "operation_id": str(uuid4()),
                    "payment_method": "cash", "items": [{"product_id": self.product, "quantity": 1}],
                }).status_code, 409)
            with self.assertRaises(OperationalError):
                self.admin.post(f"/branch-analytics/{self.main}/targets", data={"daily_target": "500"})
        finally:
            event.remove(AuditLog, "before_insert", reject_audit)
        self.assertEqual(self.admin.post(f"/branch-analytics/{self.main}/targets", data={"daily_target": "-2"}).status_code, 302)
        self.assertEqual(self.manager.post("/expenses/new", data={}, headers={"X-CSRF-Token": "invalid"}).status_code, 403)
        with self.app.app_context():
            self.assertEqual(db.session.get(BranchInventory, self.stock).stock_quantity, 6)
            for model in (AuditLog, BranchSalesTarget, InventoryTransaction, Sale, Expense):
                self.assertEqual(model.query.count(), 0)

    def test_filters_pagination_legacy_and_display_escaping(self):
        with self.app.app_context():
            actor = db.session.get(User, self.ids["manager"])
            actor.username = "<audit-test>"
            for index in range(26):
                add_audit(actor, "sale_completed", "sale", 1000 + index, branch_id=self.main)
            add_audit(actor, "sale_completed", "sale", 2001, branch_id=self.other)
            add_audit(actor, "expense_created", "expense", 2002, branch_id=self.main)
            add_audit(db.session.get(User, self.ids["admin"]), "sale_completed", "sale", 2003, branch_id=self.main)
            db.session.flush()
            for entry in AuditLog.query.all():
                entry.created_at = datetime(2026, 11, 25, 17, 59, 59) if entry.object_id != 2003 else datetime(2026, 11, 25, 18)
            db.session.add(AuditLog(user_id=self.ids["manager"], action="legacy", object_type="sale", object_id=2004,
                                    created_at=datetime(2026, 11, 24)))
            db.session.commit()

        filters = {"user_id": self.ids["manager"], "branch_id": self.main, "action": "sale_completed",
                   "date_from": "2026-11-25", "date_to": "2026-11-25"}
        first = self.admin.get("/audit-log", query_string=filters).get_data(as_text=True)
        second = self.admin.get("/audit-log", query_string={**filters, "page": "999"}).get_data(as_text=True)
        self.assertEqual(first.count("<tr>"), 26)
        self.assertEqual(second.count("<tr>"), 2)
        self.assertLess(first.index("#1025"), first.index("#1001"))
        self.assertIn("#1000", second)
        self.assertIn("action=sale_completed", second)
        self.assertNotIn("#2001", first)
        self.assertNotIn("#2002", first)
        self.assertNotIn("<audit-test>", first)
        self.assertIn("&lt;audit-test&gt;", first)
        legacy = self.admin.get("/audit-log", query_string={"user_id": self.ids["manager"], "action": "legacy"}).get_data(as_text=True)
        self.assertIn("#2004", legacy)
        self.assertIn("Не указана", legacy)
        invalid = self.admin.get("/audit-log?date_from=2026-12-10&date_to=2026-12-01").get_data(as_text=True)
        self.assertIn("Укажите корректный диапазон дат", invalid)


class AuditMigrationTests(unittest.TestCase):
    def test_migration_is_additive_repeatable_and_preserves_legacy_rows(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "bms.db"
            with self.assertRaises(ValueError):
                migrate(path)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.executescript("""
                    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL);
                    INSERT INTO users VALUES (1, 'Legacy admin');
                    CREATE TABLE audit_logs (
                        id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id),
                        action TEXT NOT NULL, object_type TEXT NOT NULL, object_id INTEGER, created_at DATETIME NOT NULL
                    );
                    INSERT INTO audit_logs VALUES (1, 1, 'legacy', 'sale', 2, '2026-11-25 00:00:00');
                """)
            self.assertEqual(migrate(path), {"added_columns": 7})
            self.assertEqual(migrate(path), {"added_columns": 0})
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM users").fetchall(), [(1, "Legacy admin")])
                self.assertEqual(conn.execute("SELECT * FROM audit_logs").fetchall(), [
                    (1, 1, "legacy", "sale", 2, "2026-11-25 00:00:00", *([None] * 7)),
                ])
                self.assertEqual(len(conn.execute("PRAGMA index_list(audit_logs)").fetchall()), 4)
