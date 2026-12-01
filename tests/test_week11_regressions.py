import unittest
from datetime import date

from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import AuditLog, Branch, BranchInventory, Category, Expense, ExpenseCategory, Notification, Product, User
from staff_session import set_staff_session


class Week11RegressionTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "week11-tests", "SQLALCHEMY_DATABASE_URI": "sqlite://",
            "ENVIRONMENT": "development", "PUBLIC_BASE_URL": None,
        })
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
            admin = User(username="admin", email="admin@example.test", password_hash="fixture-hash", role="admin")
            branch = Branch(name="Origin branch", address="Fixture")
            stock_branch = Branch(name="Stock branch", address="Fixture")
            category = Category(name="Products")
            expense_category = ExpenseCategory(name="Expenses")
            db.session.add_all([admin, branch, stock_branch, category, expense_category])
            db.session.flush()
            self.admin_id, self.branch_id, self.stock_branch_id = admin.id, branch.id, stock_branch.id
            self.category_id, self.expense_category_id = category.id, expense_category.id
            db.session.commit()
        self.client = self.app.test_client()
        set_staff_session(self.app, self.client, self.admin_id)

    def product_form(self):
        return {
            "name": "Test product", "sku": "W11", "category_id": self.category_id, "branch_id": self.branch_id,
            "stock_quantity": 0, "minimum_stock": 1, "purchase_price": "10", "selling_price": "15",
        }

    def expense_form(self):
        return {"date": date.today().isoformat(), "category_id": self.expense_category_id, "branch_id": self.branch_id,
                "description": "Test expense", "amount": "12.50"}

    def test_deleting_unused_stocked_product_resolves_alert_and_keeps_audit(self):
        self.assertEqual(self.client.post("/products/create", data=self.product_form()).status_code, 302)
        with self.app.app_context():
            product_id = Product.query.one().id
            self.assertEqual(BranchInventory.query.one().product_id, product_id)
            self.assertIsNone(Notification.query.one().resolved_at)
        response = self.client.post(f"/products/{product_id}/delete")
        self.assertEqual(response.headers["Location"], "/products")
        with self.app.app_context():
            self.assertIsNone(db.session.get(Product, product_id))
            self.assertEqual(BranchInventory.query.count(), 0)
            self.assertIsNotNone(Notification.query.one().resolved_at)
            self.assertFalse(Notification.query.one().is_read)
            self.assertEqual(AuditLog.query.filter_by(action="product_deleted").one().object_id, product_id)
            self.assertEqual(db.session.execute(text("PRAGMA foreign_key_check")).all(), [])

    def test_branch_with_non_origin_inventory_cannot_be_deleted(self):
        with self.app.app_context():
            product = Product(name="Assigned elsewhere", sku="ALT", category_id=self.category_id, branch_id=self.branch_id,
                              purchase_price=10, selling_price=15)
            db.session.add(product)
            db.session.flush()
            db.session.add(BranchInventory(branch_id=self.stock_branch_id, product_id=product.id))
            db.session.commit()
        response = self.client.post(f"/branches/{self.stock_branch_id}/delete", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Нельзя удалить филиал", response.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(Branch, self.stock_branch_id))
            self.assertEqual(BranchInventory.query.one().branch_id, self.stock_branch_id)

    def test_profile_cannot_set_a_password_longer_than_login_accepts(self):
        with self.app.app_context():
            user = db.session.get(User, self.admin_id)
            original_hash = generate_password_hash("original password")
            user.password_hash = original_hash
            db.session.commit()
        set_staff_session(self.app, self.client, self.admin_id)
        too_long = "a" * 1025
        response = self.client.post("/profile", data={
            "current_password": "original password", "new_password": too_long, "confirm_new_password": too_long,
        })
        self.assertIn("1024", response.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(db.session.get(User, self.admin_id).password_hash, original_hash)

    def test_size_limits_also_cover_routes_with_their_own_csrf_rules(self):
        anonymous = self.app.test_client()
        for path in ("/portal/login", "/portal/register"):
            with self.subTest(path=path):
                self.assertEqual(anonymous.post(path, data={"extra": "x" * 16385}).status_code, 413)
        for path in ("/loyalty/claim/validate", "/ai-assistant"):
            with self.subTest(path=path):
                response = self.client.post(path, json={"extra": "x" * 131073})
                self.assertEqual(response.status_code, 413)
                self.assertTrue(response.is_json)
        self.assertEqual(self.client.post("/ai-assistant", json={"question": "test"}).status_code, 403)

    def test_out_of_range_record_ids_are_rejected_before_sql(self):
        large = 2**63
        self.assertEqual(self.client.get(f"/products/{large}").status_code, 404)
        self.assertEqual(self.client.get("/products", query_string={"branch_id": large, "category_id": large}).status_code, 200)
        self.assertEqual(self.client.post("/products/create", data={**self.product_form(), "category_id": large}).status_code, 200)
        for category in (large, "²"):
            with self.subTest(category=category):
                response = self.client.post("/expenses/new", data={**self.expense_form(), "category_id": category})
                self.assertEqual(response.status_code, 200)
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 0)
            self.assertEqual(Expense.query.count(), 0)

    def test_out_of_range_product_prices_and_expenses_are_rejected(self):
        self.assertEqual(self.client.post("/products/create", data={**self.product_form(), "selling_price": "1e999"}).status_code, 200)
        self.assertEqual(self.client.post("/expenses/new", data={**self.expense_form(), "amount": "1e999"}).status_code, 200)
        with self.app.app_context():
            self.assertEqual(Product.query.count(), 0)
            self.assertEqual(Expense.query.count(), 0)
            self.assertEqual(AuditLog.query.count(), 0)

    def test_database_exception_omits_parameter_values(self):
        with self.app.app_context(), db.engine.connect() as connection:
            with self.assertRaises(IntegrityError) as error:
                connection.execute(text(
                    "INSERT INTO users (username, email, password_hash, role, is_active, created_at, session_version) "
                    "VALUES ('admin', 'duplicate@example.test', :password, 'admin', 1, CURRENT_TIMESTAMP, 'fixture')"
                ), {"password": "sensitive-hash-marker"})
            self.assertNotIn("sensitive-hash-marker", str(error.exception))

    def test_product_failure_does_not_log_submitted_sku(self):
        def reject_insert(mapper, connection, product):
            raise SQLAlchemyError("injected product insert failure")

        event.listen(Product, "before_insert", reject_insert)
        try:
            with self.assertLogs(self.app.logger, "ERROR") as logs:
                response = self.client.post("/products/create", data={**self.product_form(), "sku": "private-sku-marker"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("private-sku-marker", " ".join(logs.output))
        finally:
            event.remove(Product, "before_insert", reject_insert)
