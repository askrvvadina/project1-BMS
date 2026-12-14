import re
import unittest
from uuid import uuid4
from datetime import date

from werkzeug.security import generate_password_hash

from app import MAX_CART_ITEMS, MAX_STOCK_QUANTITY, STAFF_WRITE_BODY_LIMIT, create_app, db
from app.models import Branch, BranchInventory, Category, Expense, InventoryTransaction, Notification, Product, Sale, User
from staff_session import staff_form_token


class StaffCsrfTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True, "ENVIRONMENT": "development", "SECRET_KEY": "test-session",
            "PUBLIC_BASE_URL": None, "SQLALCHEMY_DATABASE_URI": "sqlite://",
        })
        self.app.add_url_rule("/test-write", view_func=lambda: ("", 204), methods=["PUT", "PATCH", "DELETE"])
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
            branch = Branch(name="Branch", address="Test")
            category = Category(name="Category")
            admin = User(username="admin", email="admin@example.test", role="admin",
                         password_hash=generate_password_hash("test password"))
            manager = User(username="manager", email="manager@example.test", role="manager",
                           password_hash="unused")
            db.session.add_all([branch, category, admin, manager])
            db.session.flush()
            product = Product(
                name="Product", sku="P1", branch_id=branch.id, category_id=category.id,
                purchase_price=10, selling_price=20,
            )
            expense = Expense(branch_id=branch.id, amount=10, date=date(2026, 1, 1),
                              category="Доставка", description="Fixture expense")
            mine = Notification(user_id=admin.id, message="Mine")
            other = Notification(user_id=manager.id, message="Other")
            db.session.add_all([product, expense, mine, other])
            db.session.flush()
            stock = BranchInventory(branch_id=branch.id, product_id=product.id, stock_quantity=2, minimum_stock=2)
            db.session.add(stock)
            db.session.flush()
            self.ids = {name: instance.id for name, instance in {
                "branch": branch, "product": product, "manager": manager, "expense": expense,
                "mine": mine, "other": other, "stock": stock,
            }.items()}
            db.session.commit()

    def sign_in(self):
        anonymous_token = staff_form_token(self.client)
        response = self.client.post("/login", data={
            "csrf_token": anonymous_token, "identifier": "admin", "password": "test password",
        })
        self.assertEqual(response.headers["Location"], "/")
        token = staff_form_token(self.client, "/profile")
        self.assertNotEqual(anonymous_token, token)
        return token

    def sale(self):
        return {
            "operation_id": str(uuid4()),
            "branch_id": self.ids["branch"], "payment_method": "cash",
            "items": [{"product_id": self.ids["product"], "quantity": 1}],
        }

    def stock_in(self, quantity):
        return {
            "action": "movement", "transaction_type": "stock_in", "quantity": quantity,
            "branch_id": self.ids["branch"], "product_id": self.ids["product"],
        }

    def test_login_requires_its_own_token_and_logout_is_protected_post(self):
        credentials = {"identifier": "admin", "password": "test password"}
        token = staff_form_token(self.client)
        foreign_token = staff_form_token(self.app.test_client())
        for data in (credentials, {**credentials, "csrf_token": foreign_token}):
            response = self.client.post("/login", data=data)
            self.assertEqual(response.status_code, 403)
            self.assertIn("Обновите страницу", response.get_data(as_text=True))
        with self.client.session_transaction() as session:
            self.assertNotIn("user_id", session)
        staff_token = self.sign_in()
        self.assertEqual(self.client.get("/logout").status_code, 405)
        self.assertEqual(self.client.post("/logout").status_code, 403)
        self.assertEqual(self.client.post("/logout", data={"csrf_token": token}).status_code, 403)
        self.assertEqual(self.client.get("/profile").status_code, 200)
        self.assertEqual(self.client.post("/logout", data={"csrf_token": staff_token}).headers["Location"], "/login")
        self.assertEqual(self.client.get("/profile").headers["Location"], "/login")

    def test_invalid_staff_writes_leave_database_unchanged(self):
        self.sign_in()
        targets = f"/branch-analytics/{self.ids['branch']}/targets"
        forms = {
            f"/products/{self.ids['product']}/delete": {},
            "/inventory": self.stock_in(3),
            f"/expenses/{self.ids['expense']}/delete": {},
            targets: {"daily_target": "125"},
            f"/users/{self.ids['manager']}/toggle-active": {},
            f"/notifications/{self.ids['mine']}/read": {},
            "/notifications/read-all": {},
        }
        for path, data in forms.items():
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, data=data).status_code, 403)
                self.assertEqual(self.client.post(path, data={**data, "csrf_token": "invalid"}).status_code, 403)
        for headers in ({}, {"X-CSRF-Token": "invalid"}):
            response = self.client.post("/sales/checkout", json=self.sale(), headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertIn("error", response.json)
        with self.app.app_context():
            self.assertEqual(Sale.query.count(), 0)
            self.assertEqual(InventoryTransaction.query.count(), 0)
            self.assertEqual(db.session.get(BranchInventory, self.ids["stock"]).stock_quantity, 2)
            self.assertIsNotNone(db.session.get(Product, self.ids["product"]))
            self.assertIsNotNone(db.session.get(Expense, self.ids["expense"]))
            self.assertTrue(db.session.get(User, self.ids["manager"]).is_active)
            self.assertFalse(db.session.get(Notification, self.ids["mine"]).is_read)
            self.assertIsNone(db.session.get(Branch, self.ids["branch"]).sales_target)

    def test_valid_pos_header_and_notification_form_token(self):
        token = self.sign_in()
        page = self.client.get("/sales").get_data(as_text=True)
        self.assertEqual(re.search(r'data-csrf-token="([^"]+)"', page)[1], token)
        sale = self.client.post("/sales/checkout", json=self.sale(), headers={"X-CSRF-Token": token})
        self.assertEqual(sale.status_code, 201)
        data = {"csrf_token": token}
        self.assertEqual(self.client.post(f"/notifications/{self.ids['mine']}/read", data=data).status_code, 302)
        self.assertEqual(self.client.post("/notifications/read-all", data=data).status_code, 302)
        with self.app.app_context():
            self.assertTrue(db.session.get(Notification, self.ids["mine"]).is_read)
            self.assertFalse(db.session.get(Notification, self.ids["other"]).is_read)

    def test_central_guard_covers_put_patch_and_delete(self):
        token = self.sign_in()
        for method in ("PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.assertEqual(self.client.open("/test-write", method=method, json={}).status_code, 403)
                self.assertEqual(self.client.open(
                    "/test-write", method=method, json={}, headers={"X-CSRF-Token": token},
                ).status_code, 204)

    def test_body_cart_and_stock_limits_prevent_mutations(self):
        token = self.sign_in()
        headers = {"X-CSRF-Token": token}
        for request_body, status in (
            ({**self.sale(), "extra": "x" * STAFF_WRITE_BODY_LIMIT}, 413),
            ({**self.sale(), "items": [{"product_id": i, "quantity": 1}
                                     for i in range(1, MAX_CART_ITEMS + 2)]}, 400),
            ({**self.sale(), "items": [{"product_id": self.ids["product"], "quantity": MAX_STOCK_QUANTITY + 1}]}, 400),
        ):
            response = self.client.post("/sales/checkout", json=request_body, headers=headers)
            self.assertEqual(response.status_code, status)
            self.assertIn("error", response.json)
        for quantity in (MAX_STOCK_QUANTITY + 1, MAX_STOCK_QUANTITY):
            # The first movement is too large on its own, and the second would exceed the stock cap.
            response = self.client.post("/inventory", data={**self.stock_in(quantity), "csrf_token": token})
            self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(Sale.query.count(), 0)
            self.assertEqual(InventoryTransaction.query.count(), 0)
            self.assertEqual(db.session.get(BranchInventory, self.ids["stock"]).stock_quantity, 2)
        self.assertEqual(self.client.post("/inventory", data={**self.stock_in(1), "csrf_token": token}).status_code, 302)
        with self.app.app_context():
            self.assertEqual(db.session.get(BranchInventory, self.ids["stock"]).stock_quantity, 3)

    def test_inventory_view_is_read_only_and_reconciliation_requires_csrf(self):
        token = self.sign_in()
        action = {"action": "sync_low_stock", "branch_id": self.ids["branch"]}
        self.assertEqual(self.client.get("/inventory").status_code, 200)
        self.assertEqual(self.client.post("/inventory", data=action).status_code, 403)
        with self.app.app_context():
            self.assertEqual(Notification.query.count(), 2)
        self.assertEqual(self.client.post("/inventory", data={**action, "csrf_token": token}).status_code, 302)
        with self.app.app_context():
            self.assertEqual(Notification.query.count(), 4)
