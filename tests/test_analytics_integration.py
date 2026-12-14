import unittest
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from flask import template_rendered
from openpyxl import load_workbook
from sqlalchemy import text

from app import create_app, db
from app.ai_context import build_ai_context
from app.models import Branch, BranchInventory, BranchSalesTarget, Category, Employee, Expense, ExpenseCategory, Product, Sale, User
from staff_session import set_staff_session


class AnalyticsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "analytics-integration-tests", "SQLALCHEMY_DATABASE_URI": "sqlite://",
            "ENVIRONMENT": "development", "PUBLIC_BASE_URL": None,
        })
        with self.app.app_context():
            db.create_all()
            self.addCleanup(db.engine.dispose)
            a = Branch(name="North", address="Fixture")
            b = Branch(name="South", address="Fixture")
            category = Category(name="Accessories")
            expense_category = ExpenseCategory(name="Delivery")
            admin = User(username="admin", email="admin@example.test", password_hash="fixture", role="admin")
            db.session.add_all([a, b, category, expense_category, admin])
            db.session.flush()
            employee = Employee(full_name="Cashier", position="Cashier", branch_id=a.id, hire_date=date(2026, 1, 1))
            worker = User(username="employee", email="employee@example.test", password_hash="fixture", role="employee", employee=employee)
            shared, north_only, unassigned = [
                Product(name=name, sku=name, category_id=category.id, branch_id=origin.id, purchase_price=1, selling_price=2)
                for name, origin in (("Shared", b), ("North only", a), ("Unassigned", b))
            ]
            db.session.add_all([worker, shared, north_only, unassigned])
            db.session.flush()
            db.session.add_all([
                BranchInventory(branch_id=a.id, product_id=shared.id, stock_quantity=2, minimum_stock=2),
                BranchInventory(branch_id=b.id, product_id=shared.id, stock_quantity=5, minimum_stock=1),
                BranchInventory(branch_id=a.id, product_id=north_only.id, stock_quantity=0, minimum_stock=0),
                BranchSalesTarget(branch_id=a.id, daily_target=100),
                BranchSalesTarget(branch_id=b.id, daily_target=200),
            ])
            entries = (
                (a, "2026-06-02 10:00:00", "90.00", "0"),
                (a, "2026-06-14 17:59:59.999999", "500.00", "0"),
                (a, "2026-06-14 18:00:00", "120.15", "20.05"),
                (a, "2026-06-30 17:59:59.999999", "45.20", "0"),
                (a, "2026-06-30 18:00:00", "54.70", "0"),
                (b, "2026-07-01 17:59:59.999999", "75.00", "0"),
                (b, "2026-07-01 18:00:00", "999.00", "0"),
            )
            sales = [Sale(branch_id=branch.id, payment_method="cash", created_by_user_id=admin.id,
                          created_at=datetime.fromisoformat(timestamp),
                          total_amount=Decimal(total), discount=Decimal(discount)) for branch, timestamp, total, discount in entries]
            db.session.add_all(sales)
            db.session.flush()
            self.a, self.b = a.id, b.id
            self.admin_id, self.worker_id = admin.id, worker.id
            self.category_id = expense_category.id
            self.in_range = {sale.id for sale in sales[2:6]}
            self.midnight_sale = sales[4].id
            db.session.commit()

        self.client = self.app.test_client()
        set_staff_session(self.app, self.client, self.admin_id)

    @contextmanager
    def template_context(self):
        contexts = []

        def capture(sender, template, context, **extra):
            contexts.append(context)

        with template_rendered.connected_to(capture, self.app):
            yield contexts

    def get_context(self, path, query, client=None):
        with self.template_context() as contexts:
            response = (client or self.client).get(path, query_string=query)
        self.assertEqual(response.status_code, 200)
        return contexts[-1]

    def expense_form(self, branch, amount):
        return {"date": "2026-06-15", "category_id": self.category_id, "branch_id": branch,
                "description": "Fixture expense", "amount": amount}

    def test_partial_month_and_bishkek_boundaries_agree_across_sales_and_targets(self):
        first_expense = self.client.post("/expenses/new", data=self.expense_form(self.a, "12.34"))
        self.assertEqual(first_expense.status_code, 302)
        self.assertEqual(self.client.post(first_expense.location + "/edit", data=self.expense_form(self.a, "12.35")).status_code, 302)
        self.assertEqual(self.client.post("/expenses/new", data=self.expense_form(self.b, "7.65")).status_code, 302)

        selected = {"start_date": "2026-06-15", "end_date": "2026-07-01"}
        with patch("app.business_today", return_value=date(2026, 7, 1)):
            page = self.get_context("/", selected)
            analytics = self.get_context("/branch-analytics", selected)
            report = self.get_context("/branch-reports", {**selected, "branch_id": self.a})["report"]
            export = self.client.get("/branch-reports", query_string={**selected, "branch_id": self.a, "download": "excel"})

        self.assertEqual(page["dashboard"]["actual_paid_sales"], Decimal("275.00"))
        self.assertEqual(page["dashboard"]["sales_count"], 4)
        self.assertEqual(page["dashboard"]["total_expenses"], Decimal("20.00"))
        self.assertEqual(page["dashboard"]["operational_difference"], Decimal("255.00"))
        self.assertEqual(page["monthly_sales"]["values"], [145.30, 129.70])
        daily = dict(zip(page["daily_sales"]["labels"], page["daily_sales"]["values"]))
        self.assertEqual((daily["15.06"], daily["30.06"], daily["01.07"]), (100.10, 45.20, 129.70))
        history = self.get_context("/sales/history", {"date_from": selected["start_date"], "date_to": selected["end_date"],
                                                      "branch_id": "all"})
        self.assertEqual({row[0].id for row in history["sales"]}, self.in_range)
        self.assertIn("01.07.2026 00:00:00", self.client.get(f"/sales/{self.midnight_sale}/receipt").get_data(as_text=True))

        self.assertEqual([row["actual_paid_revenue"] for row in analytics["branch_performance"]], [Decimal("200.00"), Decimal("75.00")])
        north_target = analytics["target_progress"][0]
        self.assertEqual(north_target["daily_target"], Decimal("100.00"))
        self.assertEqual(north_target["monthly_target"], Decimal("3100.00"))
        self.assertEqual(north_target["daily_revenue"], Decimal("54.70"))
        self.assertEqual(north_target["monthly_revenue"], Decimal("54.70"))
        self.assertEqual(report["monthly_totals"]["actual"], Decimal("200.00"))
        self.assertEqual(report["monthly_totals"]["target"], Decimal("1700.00"))
        self.assertEqual(export.status_code, 200)
        sheet = load_workbook(BytesIO(export.data), data_only=True).active
        totals = next(row for row in sheet.values if row[0] == "Period Total")
        self.assertEqual(totals[1:3], (1700, 200))

        with self.app.app_context():
            actor = db.session.get(User, self.admin_id)
            context = build_ai_context(actor, selected["start_date"], selected["end_date"])
        self.assertEqual(context["sales"]["paid_revenue"], "275.00")
        self.assertEqual(context["expenses"]["recorded_total"], "20.00")
        self.assertEqual(context["expenses"]["by_category"][0]["recorded_total"], "20.00")
        self.assertEqual(context["targets"]["period_target"], "5100.00")
        self.assertEqual(context["targets"]["actual_sales"], "275.00")
        self.assertEqual(context["operating_result"], "255.00")

    def test_legacy_whole_second_sales_use_the_same_bishkek_day_across_reports(self):
        with self.app.app_context():
            db.session.execute(text(
                "UPDATE sales SET created_at = substr(created_at, 1, 19) "
                "WHERE substr(created_at, 1, 19) IN ('2026-06-30 18:00:00', '2026-07-01 18:00:00')"
            ))
            db.session.commit()

        today = date(2026, 7, 1)
        filters = {"start_date": today.isoformat(), "end_date": today.isoformat()}
        with patch("app.business_today", return_value=today):
            dashboard = self.get_context("/", filters)
            report = self.get_context("/branch-reports", {**filters, "branch_id": "all"})["comparison_report"]
            history = self.get_context("/sales/history", {
                "date_from": today.isoformat(), "date_to": today.isoformat(), "branch_id": "all",
            })
        self.assertEqual(dashboard["dashboard"]["actual_paid_sales"], Decimal("129.70"))
        self.assertEqual(dashboard["daily_sales"]["values"], [129.70])
        self.assertEqual(report["network_totals"]["actual"], Decimal("129.70"))
        self.assertEqual({row[0].total_amount for row in history["sales"]}, {Decimal("54.70"), Decimal("75.00")})
        with self.app.app_context():
            context = build_ai_context(db.session.get(User, self.admin_id), today, today)
        self.assertEqual(context["sales"]["paid_revenue"], "129.70")

    def test_expense_precision_rejects_creates_and_edits_without_rewriting_legacy_values(self):
        invalid = self.client.post("/expenses/new", data=self.expense_form(self.a, "12.345"))
        self.assertIn("двух знаков после запятой", invalid.get_data(as_text=True))
        valid = self.client.post("/expenses/new", data=self.expense_form(self.a, "0.10"))
        self.assertEqual(valid.status_code, 302)
        invalid = self.client.post(valid.location + "/edit", data=self.expense_form(self.a, "0.001"))
        self.assertIn("двух знаков после запятой", invalid.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(Expense.query.one().amount, Decimal("0.10"))
            db.session.execute(text(
                "INSERT INTO expenses (branch_id, category_id, category, amount, description, date) "
                "VALUES (:branch, :category, 'Delivery', 0.004, 'Legacy fixture', '2026-06-15')"
            ), [{"branch": self.a, "category": self.category_id}] * 3)
            db.session.commit()
            context = build_ai_context(db.session.get(User, self.admin_id), "2026-06-15", "2026-06-15")
            self.assertEqual(context["expenses"]["recorded_total"], "0.10")
            self.assertEqual(context["expenses"]["by_category"][0]["recorded_total"], "0.10")
            self.assertEqual(db.session.execute(text("SELECT count(*) FROM expenses WHERE amount = 0.004")).scalar(), 3)
        page = self.get_context("/", {"start_date": "2026-06-15", "end_date": "2026-06-15"})
        self.assertEqual(page["dashboard"]["total_expenses"], Decimal("0.10"))

    def test_branch_kpi_matches_catalog_and_network_deduplicates_assignments(self):
        network = self.get_context("/", {})
        self.assertEqual(network["dashboard"]["active_products"], 2)
        for branch_id, expected in ((self.a, 2), (self.b, 1)):
            query = {"branch_id": branch_id}
            with self.subTest(branch=branch_id):
                self.assertEqual(self.get_context("/", query)["dashboard"]["active_products"], expected)
                self.assertEqual(len(self.get_context("/sales", query)["branch_inventory_rows"]), expected)
                self.assertEqual(len(self.get_context("/inventory", query)["branch_inventory_rows"]), expected)
        employee = self.app.test_client()
        set_staff_session(self.app, employee, self.worker_id)
        self.assertEqual(self.get_context("/", {"branch_id": self.b}, employee)["dashboard"]["active_products"], 2)
        self.client.post("/inventory", data={"action": "sync_low_stock", "branch_id": self.a})
        notifications = self.client.get("/notifications").get_data(as_text=True)
        self.assertIn("Shared", notifications)
        self.assertIn("North only", notifications)
        self.assertNotIn("Unassigned", notifications)

    def test_invalid_periods_report_errors_without_server_failure(self):
        paths = (("/", "start_date", "end_date"), ("/branch-analytics", "start_date", "end_date"),
                 ("/branch-reports", "start_date", "end_date"), ("/sales/history", "date_from", "date_to"),
                 ("/expenses", "date_from", "date_to"))
        for path, start, end in paths:
            for first, last, message in (
                ("2026-11-01", "9999-12-31", "Отчётная дата"),
                ("2026-11-02", "2026-11-01", "не может быть позже"),
                ("2024-01-01", "2025-01-01", "366 дней"),
                ("2026-02-30", "2026-03-01", "корректную начальную дату"),
            ):
                with self.subTest(path=path, first=first, last=last):
                    result = self.client.get(path, query_string={start: first, end: last, "branch_id": self.a})
                    self.assertEqual(result.status_code, 400 if path == "/branch-reports" else 200)
                    self.assertIn(message, result.get_data(as_text=True))
        self.assertEqual(self.client.get("/branch-reports", query_string={"month": "9999-12", "branch_id": self.a}).status_code, 400)
