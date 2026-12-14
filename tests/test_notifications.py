import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, current_thread
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import create_app, db
from app.models import AuditLog, Branch, BranchInventory, Category, Employee, InventoryTransaction, Notification, Product, User
from staff_session import set_staff_session, staff_form_token


class NotificationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory, "notifications.sqlite").as_posix()
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "notification-tests", "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database}",
            "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 0}},
            "ENVIRONMENT": "development", "PUBLIC_BASE_URL": None,
        })
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
            branch = Branch(name="Stock location", address="Fixture")
            other_branch = Branch(name="Manager location", address="Fixture")
            category = Category(name="Fixture category")
            users = [
                User(username=role, email=f"{role}@example.test", password_hash="unused",
                     role="manager" if role == "inactive" else role, is_active=role != "inactive")
                for role in ("admin", "manager", "inactive", "employee")
            ]
            db.session.add_all([branch, other_branch, category, *users])
            db.session.flush()
            assigned_manager = Employee(
                full_name="Assigned manager", position="Manager", branch_id=other_branch.id,
                hire_date=date(2026, 1, 1),
            )
            product = Product(
                branch_id=branch.id, category_id=category.id, name="Test item", sku="P1",
                purchase_price=10, selling_price=20,
            )
            db.session.add_all([assigned_manager, product])
            db.session.flush()
            users[1].employee_id = assigned_manager.id
            inventory = BranchInventory(
                branch_id=branch.id, product_id=product.id, stock_quantity=3, minimum_stock=2,
            )
            db.session.add(inventory)
            db.session.flush()
            self.ids = {user.username: user.id for user in users}
            self.branch_id, self.product_id, self.inventory_id = branch.id, product.id, inventory.id
            self.other_branch_id = other_branch.id
            db.session.commit()
        self.admin = self.client_for("admin")

    def client_for(self, username, *, send_staff_token=True):
        client = self.app.test_client()
        set_staff_session(self.app, client, self.ids[username], send_staff_token=send_staff_token)
        return client

    def stock_post(self, action, **fields):
        response = self.admin.post("/inventory", data={
            "action": action, "branch_id": self.branch_id, "product_id": self.product_id, **fields,
        })
        self.assertEqual(response.status_code, 302)

    def move(self, transaction_type, quantity):
        self.stock_post("movement", transaction_type=transaction_type, quantity=quantity)

    def alerts(self, username):
        with self.app.app_context():
            return Notification.query.filter_by(user_id=self.ids[username]).order_by(Notification.id).all()

    def test_read_and_resolution_are_independent_and_recurrence_creates_new_alert(self):
        self.move("write_off", 1)
        first, = self.alerts("admin")
        self.assertEqual(first.branch_id, self.branch_id)
        self.assertFalse(first.is_read)
        self.assertIsNone(first.resolved_at)
        manager_first, = self.alerts("manager")
        self.assertEqual(first.event_key, manager_first.event_key)
        self.assertIn("Активно", self.admin.get("/notifications").get_data(as_text=True))

        self.assertEqual(self.admin.post(f"/notifications/{first.id}/read").status_code, 302)
        self.move("write_off", 1)
        read_alert, = self.alerts("admin")
        self.assertEqual(read_alert.id, first.id)
        self.assertTrue(read_alert.is_read)
        self.assertIsNone(read_alert.resolved_at)
        self.assertIn("Current stock: 1", read_alert.message)

        self.move("stock_in", 2)
        resolved, = self.alerts("admin")
        self.assertIsNotNone(resolved.resolved_at)
        self.assertTrue(resolved.is_read)
        expired_unread, = self.alerts("manager")
        self.assertIsNotNone(expired_unread.resolved_at)
        self.assertFalse(expired_unread.is_read)
        manager_page = self.client_for("manager").get("/notifications").get_data(as_text=True)
        self.assertIn("Устранено", manager_page)
        self.assertIn("Уведомления (1 непрочитанных)", manager_page)

        self.move("write_off", 1)
        old, new = self.alerts("admin")
        self.assertEqual(old.id, first.id)
        self.assertIsNotNone(old.resolved_at)
        self.assertEqual(new.event_key, old.event_key)
        self.assertNotEqual(new.id, old.id)
        self.assertIsNone(new.resolved_at)
        self.assertFalse(new.is_read)

    def test_assign_and_threshold_changes_generate_and_resolve_stock_alerts(self):
        self.stock_post("assign", branch_id=self.other_branch_id, initial_stock=0, minimum_stock=1)
        self.stock_post("threshold", minimum_stock=3)
        first, second = self.alerts("admin")
        self.assertEqual({first.branch_id, second.branch_id}, {self.branch_id, self.other_branch_id})
        self.stock_post("threshold", minimum_stock=1)
        first, second = self.alerts("admin")
        self.assertIsNone(first.resolved_at)
        self.assertIsNotNone(second.resolved_at)

    def test_threshold_reconciliation_uses_stock_committed_by_concurrent_checkout(self):
        with self.app.app_context():
            db.session.get(BranchInventory, self.inventory_id).minimum_stock = 0
            db.session.commit()
        read_threshold, resume = Event(), Event()
        replies = []
        threshold_client = self.client_for("admin")
        checkout_client = self.client_for("admin")
        sale = {"operation_id": str(uuid4()), "branch_id": self.branch_id, "payment_method": "cash",
                "items": [{"product_id": self.product_id, "quantity": 1}]}

        def threshold_update():
            replies.append(threshold_client.post("/inventory", data={
                "action": "threshold", "branch_id": self.branch_id, "product_id": self.product_id, "minimum_stock": 2,
            }))

        worker = Thread(target=threshold_update)

        def pause_threshold(db_session, instance):
            if current_thread() is worker and isinstance(instance, BranchInventory):
                read_threshold.set()
                if not resume.wait(10):
                    raise RuntimeError("threshold test timed out")

        event.listen(Session, "loaded_as_persistent", pause_threshold)
        try:
            worker.start()
            try:
                self.assertTrue(read_threshold.wait(10))
                checkout = checkout_client.post("/sales/checkout", json=sale)
                self.assertEqual(checkout.status_code, 201)
            finally:
                resume.set()
                worker.join(timeout=10)
        finally:
            event.remove(Session, "loaded_as_persistent", pause_threshold)
        self.assertEqual([reply.status_code for reply in replies], [302])
        with self.app.app_context():
            inventory = db.session.get(BranchInventory, self.inventory_id)
            self.assertEqual((inventory.stock_quantity, inventory.minimum_stock), (2, 2))
            self.assertEqual(InventoryTransaction.query.count(), 1)
            self.assertEqual({row.action for row in AuditLog.query.all()}, {"sale_completed", "inventory_threshold_changed"})
        alerts = self.alerts("admin")
        self.assertEqual(len(alerts), 1)
        self.assertIsNone(alerts[0].resolved_at)
        self.assertIn("Current stock: 2", alerts[0].message)

    def test_recipient_scope_applies_to_creation_feed_bell_and_read_actions(self):
        self.move("write_off", 1)
        self.assertEqual(len(self.alerts("manager")), 1)
        self.assertEqual(self.alerts("inactive"), [])
        self.assertEqual(self.alerts("employee"), [])
        manager_alert, = self.alerts("manager")
        self.admin.post(f"/notifications/{manager_alert.id}/read")
        self.assertFalse(self.alerts("manager")[0].is_read)

        with self.app.app_context():
            manager_id = self.ids["manager"]
            db.session.add_all([
                Notification(user_id=manager_id, message="Low stock alert [Product #1]: Legacy secret"),
                Notification(user_id=manager_id, message="Personal notice"),
            ])
            db.session.get(User, manager_id).role = "employee"
            db.session.commit()
        client = self.client_for("manager")
        page = client.get("/notifications").get_data(as_text=True)
        self.assertIn("Personal notice", page)
        self.assertNotIn("Stock location", page)
        self.assertNotIn("Legacy secret", page)
        self.assertIn("Уведомления (1 непрочитанных)", page)
        client.post(f"/notifications/{manager_alert.id}/read")
        client.post("/notifications/read-all")
        self.assertEqual([row.is_read for row in self.alerts("manager")], [False, False, True])
        self.move("write_off", 1)
        self.assertIn("Current stock: 2", self.alerts("manager")[0].message)

    def test_notification_pagination_and_mark_all_across_pages(self):
        with self.app.app_context():
            db.session.add_all([
                Notification(user_id=self.ids["admin"], message=f"Fixture alert {index:02d}")
                for index in range(27)
            ])
            db.session.commit()
        first = self.admin.get("/notifications").get_data(as_text=True)
        second = self.admin.get("/notifications?page=2").get_data(as_text=True)
        self.assertEqual(first.count('<article class="notification-card'), 25)
        self.assertEqual(second.count('<article class="notification-card'), 2)
        self.assertIn("Уведомления (27 непрочитанных)", second)
        self.assertIn("Страница 2 из 2", second)
        self.assertIn("Статус не подтверждён", second)
        self.assertNotIn("Fixture alert 00", first)
        response = self.admin.post("/notifications/read-all", data={"page": 2}, follow_redirects=True)
        self.assertIn("Уведомления (0 непрочитанных)", response.get_data(as_text=True))
        self.assertTrue(all(alert.is_read for alert in self.alerts("admin")))

    def test_alerts_roll_back_with_the_stock_change(self):
        with patch.object(db.session, "commit", side_effect=OperationalError(None, None, Exception("fixture"))):
            self.move("write_off", 1)
        self.assertEqual(self.alerts("admin"), [])
        with self.app.app_context():
            self.assertEqual(db.session.get(BranchInventory, self.inventory_id).stock_quantity, 3)
            self.assertEqual(InventoryTransaction.query.count(), 0)

    def test_get_is_read_only_and_read_and_reconcile_still_require_csrf(self):
        self.move("write_off", 1)
        client = self.client_for("admin", send_staff_token=False)
        rows = self.alerts("admin")
        response = client.get("/inventory")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([alert.id for alert in self.alerts("admin")], [rows[0].id])
        self.assertEqual(client.post("/inventory", data={"action": "sync_low_stock"}).status_code, 403)
        self.assertEqual(client.post("/notifications/read-all").status_code, 403)
        self.assertFalse(self.alerts("admin")[0].is_read)
        token = staff_form_token(client, "/notifications")
        self.assertEqual(client.post("/notifications/read-all", data={"csrf_token": token}).status_code, 302)
