import json
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app import create_app, db
from app.ai_context import build_ai_context
from app.models import Branch, BranchSalesTarget, Employee, Expense, ExpenseCategory, Sale, User


class AiContextTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "ai-context.sqlite"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "ai-context-tests",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path.as_posix()}",
        })
        with self.app.app_context():
            db.create_all()
            self.branch_a = Branch(name="Alpha", address="A")
            self.branch_b = Branch(name="Bravo", address="B")
            self.branch_zero = Branch(name="Charlie", address="C")
            admin = User(username="context-admin", email="context-admin@test.invalid", password_hash="admin-secret-hash", role="admin")
            manager = User(username="context-manager", email="context-manager@test.invalid", password_hash="manager-secret-hash", role="manager")
            employee = Employee(
                full_name="Private Employee Name",
                position="Seller",
                hire_date=date(2025, 1, 1),
                branch_id=1,
                phone="555-0100",
                email="private.employee@test.invalid",
            )
            db.session.add_all([self.branch_a, self.branch_b, self.branch_zero, admin, manager, employee])
            db.session.flush()
            employee.branch_id = self.branch_a.id
            employee_user = User(
                username="context-employee",
                email="context-employee@test.invalid",
                password_hash="employee-secret-hash",
                role="employee",
                employee_id=employee.id,
            )
            db.session.add(employee_user)
            db.session.flush()
            self.ids = {
                "admin": admin.id,
                "manager": manager.id,
                "employee": employee_user.id,
                "branch_a": self.branch_a.id,
                "branch_b": self.branch_b.id,
                "branch_zero": self.branch_zero.id,
            }
            db.session.add_all([
                BranchSalesTarget(branch_id=self.branch_a.id, daily_target=Decimal("10.00"), monthly_target=Decimal("0.00")),
                BranchSalesTarget(branch_id=self.branch_b.id, daily_target=Decimal("20.00"), monthly_target=Decimal("0.00")),
                BranchSalesTarget(branch_id=self.branch_zero.id, daily_target=Decimal("0.00"), monthly_target=Decimal("0.00")),
            ])
            expense_category = ExpenseCategory(name="Context category")
            db.session.add(expense_category)
            db.session.flush()
            db.session.add_all([
                Sale(branch_id=self.branch_a.id, total_amount=Decimal("100.00"), discount=Decimal("20.00"), payment_method="cash", created_at=datetime(2026, 6, 1, 0, 0)),
                Sale(branch_id=self.branch_a.id, total_amount=Decimal("50.00"), discount=Decimal("0.00"), payment_method="card", created_at=datetime(2026, 6, 3, 23, 59, 59)),
                Sale(branch_id=self.branch_b.id, total_amount=Decimal("200.00"), discount=Decimal("30.00"), payment_method="cash", created_at=datetime(2026, 6, 2, 12, 0)),
                Sale(branch_id=self.branch_b.id, total_amount=Decimal("999.00"), discount=Decimal("0.00"), payment_method="cash", created_at=datetime(2026, 5, 31, 23, 59, 59)),
                Sale(branch_id=self.branch_a.id, total_amount=Decimal("999.00"), discount=Decimal("0.00"), payment_method="cash", created_at=datetime(2026, 6, 4, 0, 0)),
                Expense(date=date(2026, 6, 1), amount=Decimal("15.00"), description="Private expense note", category_id=expense_category.id, category="Context category", branch_id=self.branch_a.id),
                Expense(date=date(2026, 6, 2), amount=Decimal("25.00"), description="Another private note", category_id=expense_category.id, category="Context category", branch_id=self.branch_b.id),
            ])
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def actor(self, role):
        with self.app.app_context():
            return db.session.get(User, self.ids[role])

    def build(self, role="admin", start=date(2026, 6, 1), end=date(2026, 6, 3), branch_id=None):
        with self.app.app_context():
            return build_ai_context(db.session.get(User, self.ids[role]), start, end, branch_id)

    def test_admin_and_manager_are_authorized(self):
        for role in ("admin", "manager"):
            with self.subTest(role=role):
                self.assertEqual(self.build(role)["scope"]["type"], "network")

    def test_employee_is_denied(self):
        with self.assertRaises(PermissionError):
            self.build("employee")

    def test_unavailable_branch_is_denied(self):
        with self.assertRaises(PermissionError):
            self.build(branch_id=999)

    def test_period_validation_and_inclusive_366_day_limit(self):
        context = self.build(start="2026-01-01", end="2027-01-01")
        self.assertEqual(context["date_range"]["inclusive_days"], 366)
        with self.assertRaisesRegex(ValueError, "cannot exceed 366"):
            self.build(start=date(2026, 1, 1), end=date(2027, 1, 2))
        with self.assertRaisesRegex(ValueError, "on or before"):
            self.build(start=date(2026, 6, 4), end=date(2026, 6, 3))
        with self.assertRaises(ValueError):
            self.build(start=datetime(2026, 6, 1), end=date(2026, 6, 3))

    def test_cross_month_period_and_day_boundaries(self):
        with self.app.app_context():
            context = build_ai_context(
                db.session.get(User, self.ids["admin"]),
                date(2026, 5, 31),
                date(2026, 6, 1),
            )
        self.assertEqual(context["date_range"]["inclusive_days"], 2)
        self.assertEqual(context["sales"]["paid_revenue"], "1079.00")
        self.assertEqual(context["daily_sales_trend"], [
            {"date": "2026-05-31", "paid_revenue": "999.00"},
            {"date": "2026-06-01", "paid_revenue": "80.00"},
        ])

    def test_revenue_discounts_targets_and_expenses(self):
        context = self.build()
        self.assertEqual(context["sales"], {
            "paid_revenue": "300.00",
            "sales_count": 3,
            "average_check": "100.00",
        })
        self.assertEqual(context["expenses"]["recorded_total"], "40.00")
        self.assertEqual(context["operating_result"], "260.00")
        self.assertEqual(context["targets"]["daily_target"], "30.00")
        self.assertEqual(context["targets"]["period_target"], "90.00")
        self.assertEqual(context["targets"]["actual_sales"], "300.00")
        self.assertEqual(context["targets"]["difference"], "210.00")
        self.assertEqual(context["targets"]["completion_percentage"], "333.33")
        self.assertEqual(context["targets"]["basis"], "currently_configured_daily_targets_applied_to_requested_period")

    def test_network_aggregation_includes_zero_sales_and_zero_targets(self):
        context = self.build()
        self.assertEqual(context["scope"]["branch_count"], 3)
        self.assertEqual(len(context["branch_comparisons"]), 3)
        zero_branch = next(row for row in context["branch_comparisons"] if row["branch_name"] == "Charlie")
        self.assertEqual(zero_branch["paid_revenue"], "0.00")
        self.assertEqual(zero_branch["sales_count"], 0)
        self.assertEqual(zero_branch["period_target"], "0.00")
        self.assertIsNone(zero_branch["completion_percentage"])
        self.assertEqual(context["daily_sales_trend"], [
            {"date": "2026-06-01", "paid_revenue": "80.00"},
            {"date": "2026-06-02", "paid_revenue": "170.00"},
            {"date": "2026-06-03", "paid_revenue": "50.00"},
        ])

    def test_selected_branch_scope_and_zero_sales(self):
        context = self.build(branch_id=str(self.ids["branch_zero"]))
        self.assertEqual(context["scope"]["type"], "branch")
        self.assertEqual(context["sales"]["paid_revenue"], "0.00")
        self.assertEqual(context["sales"]["sales_count"], 0)
        self.assertEqual(context["sales"]["average_check"], "0.00")
        self.assertEqual(context["expenses"]["recorded_total"], "0.00")

    def test_json_serialization_and_sensitive_data_absence(self):
        context = self.build()
        encoded = json.dumps(context, sort_keys=True)
        decoded = json.loads(encoded)
        self.assertEqual(decoded, context)
        for secret in (
            "Private Employee Name",
            "private.employee@test.invalid",
            "admin-secret-hash",
            "Private expense note",
            "customer_id",
            "payment_method",
            "created_by_user_id",
        ):
            self.assertNotIn(secret, encoded)


if __name__ == "__main__":
    unittest.main()