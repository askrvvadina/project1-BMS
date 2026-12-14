import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook

from app import create_app, db
from app.reporting_dates import business_today
from staff_session import set_staff_session
from app.models import Branch, BranchSalesTarget, Employee, Sale, User
from app.sales_targets import calculate_target_progress


class BranchAnalyticsPageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "branch-analytics.sqlite"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "branch-analytics-tests",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path.as_posix()}",
        })
        with self.app.app_context():
            db.create_all()
            branch_a = Branch(name="Alpha Analytics", address="A")
            branch_b = Branch(name="Beta Analytics", address="B")
            branch_empty = Branch(name="Empty Analytics", address="C")
            db.session.add_all([branch_a, branch_b, branch_empty])
            db.session.flush()

            employee_a = Employee(
                full_name="Employee A",
                position="Seller",
                hire_date=date(2025, 1, 1),
                branch_id=branch_a.id,
            )
            db.session.add(employee_a)
            db.session.flush()
            users = [
                User(username="analytics-admin", email="analytics-admin@test.invalid", password_hash="test", role="admin"),
                User(username="analytics-manager", email="analytics-manager@test.invalid", password_hash="test", role="manager"),
                User(username="analytics-employee", email="analytics-employee@test.invalid", password_hash="test", role="employee", employee_id=employee_a.id),
                User(username="analytics-unassigned", email="analytics-unassigned@test.invalid", password_hash="test", role="employee"),
            ]
            db.session.add_all(users)
            db.session.add_all([
                Sale(branch_id=branch_a.id, total_amount=Decimal("100.00"), discount=Decimal("10.00"), payment_method="cash", created_at=datetime(2026, 6, 10, 9, 0)),
                Sale(branch_id=branch_a.id, total_amount=Decimal("80.00"), discount=Decimal("0.00"), payment_method="card", created_at=datetime(2026, 6, 11, 9, 0)),
                Sale(branch_id=branch_b.id, total_amount=Decimal("55.00"), discount=None, payment_method="cash", created_at=datetime(2026, 6, 10, 9, 0)),
                Sale(branch_id=branch_a.id, total_amount=Decimal("500.00"), discount=Decimal("0.00"), payment_method="cash", created_at=datetime(2026, 5, 10, 9, 0)),
            ])
            db.session.commit()
            self.ids = {
                "admin": users[0].id,
                "manager": users[1].id,
                "employee": users[2].id,
                "unassigned": users[3].id,
                "branch_a": branch_a.id,
                "branch_b": branch_b.id,
                "branch_empty": branch_empty.id,
            }

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def client_for(self, key):
        client = self.app.test_client()
        set_staff_session(self.app, client, self.ids[key])
        return client

    def test_admin_and_manager_can_see_all_branch_rows(self):
        for role in ("admin", "manager"):
            with self.subTest(role=role):
                response = self.client_for(role).get("/branch-analytics")
                html = response.get_data(as_text=True)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Alpha Analytics", html)
                self.assertIn("Beta Analytics", html)
                self.assertIn("Empty Analytics", html)

    def test_employee_is_isolated_to_assigned_branch(self):
        response = self.client_for("employee").get("/branch-analytics")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Alpha Analytics", html)
        self.assertNotIn("Beta Analytics", html)
        self.assertNotIn("Empty Analytics", html)

    def test_employee_without_branch_fails_closed(self):
        response = self.client_for("unassigned").get("/branch-analytics")
        self.assertEqual(response.status_code, 403)

    def test_date_filter_and_financial_values(self):
        response = self.client_for("admin").get(
            "/branch-analytics?start_date=2026-06-10&end_date=2026-06-11"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("170.00 сом", html)
        self.assertIn("85.00 сом", html)
        self.assertIn("55.00 сом", html)
        self.assertIn("0.00 сом", html)
        self.assertIn('value="2026-06-10"', html)
        self.assertIn('value="2026-06-11"', html)

    def test_invalid_dates_are_reported_and_preserved(self):
        response = self.client_for("admin").get(
            "/branch-analytics?start_date=bad&end_date=also-bad"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Некорректный диапазон дат", html)
        self.assertIn('value="bad"', html)
        self.assertIn('value="also-bad"', html)

    def test_zero_sales_branch_is_rendered(self):
        response = self.client_for("admin").get("/branch-analytics")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Empty Analytics", html)
        table_start = html.index('<tbody>')
        empty_position = html.index("Empty Analytics", table_start)
        row = html[empty_position:html.index("</tr>", empty_position)]
        self.assertIn("0.00 сом", row)
        self.assertRegex(row, r"\n\s*<td>0</td>")

    def test_target_progress_calculations(self):
        normal = calculate_target_progress(Decimal("100.00"), Decimal("125.00"))
        self.assertEqual(normal["achievement_percentage"], Decimal("125.00"))
        self.assertEqual(normal["remaining_amount"], Decimal("0.00"))

        zero = calculate_target_progress(Decimal("0.00"), Decimal("100.00"))
        self.assertTrue(zero["is_unset"])
        self.assertIsNone(zero["achievement_percentage"])
        self.assertEqual(zero["remaining_amount"], Decimal("0.00"))

    def test_admin_controls_only_visible_and_postable_by_admin(self):
        admin_html = self.client_for("admin").get("/branch-analytics").get_data(as_text=True)
        manager_html = self.client_for("manager").get("/branch-analytics").get_data(as_text=True)
        employee_html = self.client_for("employee").get("/branch-analytics").get_data(as_text=True)
        self.assertIn("branch-target-form", admin_html)
        self.assertNotIn("branch-target-form", manager_html)
        self.assertNotIn("branch-target-form", employee_html)

        self.assertEqual(
            self.client_for("manager").post(
                f"/branch-analytics/{self.ids['branch_a']}/targets",
                data={"daily_target": "1", "monthly_target": "2"},
            ).status_code,
            403,
        )
        response = self.client_for("admin").post(
            f"/branch-analytics/{self.ids['branch_a']}/targets",
            data={"daily_target": "20000.25", "monthly_target": "600000.50"},
        )
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            targets = BranchSalesTarget.query.filter_by(branch_id=self.ids["branch_a"]).one()
            self.assertEqual(targets.daily_target, Decimal("20000.25"))

    def test_current_progress_uses_actual_paid_revenue(self):
        with self.app.app_context():
            branch = db.session.get(Branch, self.ids["branch_a"])
            db.session.add(Sale(
                branch_id=branch.id,
                total_amount=Decimal("100.00"),
                discount=Decimal("15.00"),
                payment_method="cash",
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            ))
            db.session.commit()

        html = self.client_for("admin").get("/branch-analytics").get_data(as_text=True)
        alpha_card = html[html.index("Alpha Analytics"):html.index("Beta Analytics")]
        self.assertIn("85.00 / 15000.00 сом", alpha_card)

    def test_monthly_report_page_filters_branch_and_month(self):
        response = self.client_for("manager").get(
            f"/branch-reports?branch_id={self.ids['branch_b']}&month=2026-06"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Beta Analytics — 06/2026", html)
        self.assertIn('value="2026-06"', html)
        self.assertIn("2026-06-30", html)
        self.assertIn("55.00", html)
        self.assertIn("Для прошлого месяца применена текущая дневная цель филиала.", html)
        self.assertIn("<th>Дата</th>", html)
        self.assertIn("<th>Выполнение, %</th>", html)
        self.assertIn(
            f'href="/branch-reports?branch_id={self.ids["branch_b"]}'
            '&amp;month=2026-06&amp;download=excel" '
            f'download="branch-report-{self.ids["branch_b"]}-2026-06.xlsx"',
            html,
        )
        self.assertEqual(html.count(">Скачать Excel</a>"), 1)
        self.assertEqual(html.count(">Открыть WhatsApp Web</a>"), 1)
        self.assertIn(
            'href="https://web.whatsapp.com/" target="_blank" rel="noopener noreferrer"',
            html,
        )
        self.assertNotIn("Share Excel", html)

    def test_xlsx_exports_store_formula_like_branch_names_as_literal_text(self):
        name = "=1+1"
        with self.app.app_context():
            db.session.get(Branch, self.ids["branch_a"]).name = name
            db.session.commit()
        client = self.client_for("admin")
        for branch_id in (self.ids["branch_a"], "all"):
            with self.subTest(branch_id=branch_id):
                response = client.get(f"/branch-reports?branch_id={branch_id}&month=2026-06&download=excel")
                self.assertEqual(response.status_code, 200)
                sheet = load_workbook(BytesIO(response.data)).active
                cell = sheet["A6"] if branch_id == "all" else sheet["A1"]
                self.assertEqual((cell.value, cell.data_type), (name, "s"))
                self.assertEqual(sheet["B6"].data_type, "n")
                self.assertEqual(sheet["B6"].number_format, "0.00")

    def test_report_has_expected_actions_and_preserves_analytics_filters(self):
        requests = (
            f"/branch-reports?branch_id={self.ids['branch_a']}&month=2026-06"
            "&analytics_start_date=2026-06-01&analytics_end_date=2026-06-15",
            "/branch-reports?branch_id=all&month=2026-06"
            "&analytics_start_date=2026-06-01&analytics_end_date=2026-06-15",
        )
        for request_path in requests:
            with self.subTest(request_path=request_path):
                response = self.client_for("manager").get(request_path)
                html = response.get_data(as_text=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(html.count(">Скачать Excel</a>"), 1)
                self.assertEqual(html.count(">Открыть WhatsApp Web</a>"), 1)
                self.assertNotIn("Share Excel", html)
                self.assertNotIn("branchReportShare", html)
                self.assertEqual(html.count('src="/static/js/branch_report.js" defer'), 1)
                self.assertEqual(html.count('aria-describedby="branch-report-whatsapp-hint"'), 1)
                self.assertIn("Прикрепите скачанный Excel-файл вручную", html)
                self.assertIn(
                    'href="/branch-analytics?start_date=2026-06-01&amp;end_date=2026-06-15"',
                    html,
                )
                self.assertIn(
                    'href="https://web.whatsapp.com/" target="_blank" rel="noopener noreferrer"',
                    html,
                )

    def test_analytics_report_link_carries_safe_date_filter_parameters(self):
        response = self.client_for("manager").get(
            "/branch-analytics?start_date=2026-06-10&end_date=2026-06-11"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'href="/branch-reports?analytics_start_date=2026-06-10'
            '&amp;analytics_end_date=2026-06-11"',
            html,
        )

    def test_monthly_comparison_uses_selected_month_and_authorized_branch_scope(self):
        response = self.client_for("manager").get(
            "/branch-reports?branch_id=all&month=2026-06"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Сравнение филиалов — 06/2026", html)
        self.assertIn('value="all" selected', html)
        self.assertIn("Alpha Analytics", html)
        self.assertIn("Beta Analytics", html)
        self.assertIn("Факт за месяц", html)
        self.assertIn("Итого по доступным филиалам", html)
        self.assertIn(
            'href="/branch-reports?branch_id=all&amp;month=2026-06&amp;download=excel"',
            html,
        )

        admin_response = self.client_for("admin").get(
            "/branch-reports?branch_id=all&month=2026-06"
        )
        self.assertEqual(admin_response.status_code, 200)
        self.assertIn("Beta Analytics", admin_response.get_data(as_text=True))

        employee_response = self.client_for("employee").get(
            "/branch-reports?branch_id=all&month=2026-06"
        )
        employee_html = employee_response.get_data(as_text=True)
        self.assertEqual(employee_response.status_code, 200)
        self.assertIn("Alpha Analytics", employee_html)
        self.assertNotIn("Beta Analytics", employee_html)

    def test_monthly_comparison_excel_matches_selected_month_and_employee_scope(self):
        manager_response = self.client_for("manager").get(
            "/branch-reports?branch_id=all&month=2026-06&download=excel"
        )
        self.assertEqual(manager_response.status_code, 200)
        self.assertEqual(
            manager_response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertEqual(
            manager_response.headers["Content-Disposition"],
            "attachment; filename=branch-report-comparison-2026-06.xlsx",
        )
        manager_sheet = load_workbook(
            BytesIO(manager_response.data), data_only=True
        )["Branch Comparison"]
        self.assertEqual(manager_sheet["A2"].value, datetime(2026, 6, 1))
        self.assertEqual(
            [manager_sheet.cell(row=row, column=1).value for row in (6, 7, 8, 9)],
            ["Alpha Analytics", "Beta Analytics", "Empty Analytics", "Network Total"],
        )
        self.assertEqual(manager_sheet["C6"].value, 170)
        self.assertEqual(manager_sheet["C7"].value, 55)
        self.assertEqual(manager_sheet["C9"].value, 225)
        self.assertEqual(manager_sheet["E9"].number_format, "0.00%")

        employee_response = self.client_for("employee").get(
            "/branch-reports?branch_id=all&month=2026-06&download=excel"
        )
        self.assertEqual(employee_response.status_code, 200)
        employee_sheet = load_workbook(
            BytesIO(employee_response.data), data_only=True
        )["Branch Comparison"]
        self.assertEqual(employee_sheet["A6"].value, "Alpha Analytics")
        self.assertEqual(employee_sheet["A7"].value, "Assigned Branch Total")
        self.assertIsNone(employee_sheet["A8"].value)

    def test_custom_range_filters_single_branch_report_and_excel(self):
        url = (
            f"/branch-reports?branch_id={self.ids['branch_a']}&month=2026-06"
            "&start_date=2026-06-10&end_date=2026-06-11"
        )
        response = self.client_for("manager").get(url)
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="2026-06-10"', html)
        self.assertIn('value="2026-06-11"', html)
        self.assertIn("2026-06-10", html)
        self.assertIn("2026-06-11", html)
        self.assertNotIn("2026-06-12", html)
        self.assertIn("Итоги периода", html)
        self.assertIn("30000.00", html)
        self.assertIn("170.00", html)
        self.assertIn("branch-report-", html)
        self.assertIn("start_date=2026-06-10", html)
        self.assertIn("end_date=2026-06-11", html)
        self.assertIn('href="https://web.whatsapp.com/"', html)
        self.assertIn('target="_blank" rel="noopener noreferrer"', html)
        self.assertEqual(html.count(">Открыть WhatsApp Web</a>"), 1)
        self.assertIn('id="branchReportStartDate"', html)
        self.assertIn('id="branchReportEndDate"', html)

        export = self.client_for("manager").get(
            url + "&download=excel"
        )
        self.assertEqual(export.status_code, 200)
        self.assertEqual(
            export.headers["Content-Disposition"],
            f"attachment; filename=branch-report-{self.ids['branch_a']}-"
            "2026-06-10-2026-06-11.xlsx",
        )
        sheet = load_workbook(BytesIO(export.data), data_only=True)["Monthly Report"]
        self.assertEqual(sheet["A2"].value, datetime(2026, 6, 10))
        self.assertEqual(sheet["B2"].value, datetime(2026, 6, 11))
        self.assertEqual(sheet["C6"].value, 90)
        self.assertEqual(sheet["C7"].value, 80)
        self.assertEqual(sheet["B9"].value, 30000)
        self.assertEqual(sheet["C9"].value, 170)
        self.assertEqual(sheet["E9"].value, 0.0057)
        self.assertEqual(sheet["E9"].number_format, "0.00%")

        cross_month_url = (
            f"/branch-reports?branch_id={self.ids['branch_a']}&month=2026-06"
            "&start_date=2026-06-30&end_date=2026-07-02&download=excel"
        )
        cross_month_export = self.client_for("manager").get(cross_month_url)
        self.assertEqual(cross_month_export.status_code, 200)
        cross_month_sheet = load_workbook(
            BytesIO(cross_month_export.data), data_only=True
        )["Monthly Report"]
        self.assertEqual(cross_month_sheet["A2"].value, datetime(2026, 6, 30))
        self.assertEqual(cross_month_sheet["B2"].value, datetime(2026, 7, 2))
        self.assertEqual(cross_month_sheet["B10"].value, 45000)
        self.assertEqual(cross_month_sheet["C10"].value, 0)

    def test_custom_range_comparison_xlsx_matches_authorized_scope_and_totals(self):
        filters_url = (
            "/branch-reports?branch_id=all&month=2026-06"
            "&start_date=2026-06-10&end_date=2026-06-11"
        )
        page = self.client_for("manager").get(filters_url)
        page_html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn(
            'href="/branch-reports?branch_id=all&amp;month=2026-06'
            '&amp;start_date=2026-06-10&amp;end_date=2026-06-11&amp;download=excel" '
            'download="branch-report-comparison-2026-06-10-2026-06-11.xlsx"',
            page_html,
        )

        url = filters_url + "&download=excel"
        response = self.client_for("manager").get(url)
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.data), data_only=True)[
            "Branch Comparison"
        ]
        self.assertEqual(sheet["A2"].value, datetime(2026, 6, 10))
        self.assertEqual(sheet["B2"].value, datetime(2026, 6, 11))
        self.assertEqual(sheet["B6"].value, 30000)
        self.assertEqual(sheet["C6"].value, 170)
        self.assertEqual(sheet["C7"].value, 55)
        self.assertEqual(sheet["C8"].value, 0)
        self.assertEqual(sheet["C9"].value, 225)

        employee_response = self.client_for("employee").get(url)
        self.assertEqual(employee_response.status_code, 200)
        employee_sheet = load_workbook(
            BytesIO(employee_response.data), data_only=True
        )["Branch Comparison"]
        self.assertEqual(employee_sheet["A6"].value, "Alpha Analytics")
        self.assertEqual(employee_sheet["A7"].value, "Assigned Branch Total")
        self.assertIsNone(employee_sheet["A8"].value)

    def test_custom_range_validation_and_branch_authorization(self):
        client = self.client_for("manager")
        base_url = (
            f"/branch-reports?branch_id={self.ids['branch_a']}&month=2026-06"
        )
        invalid_ranges = (
            ("start_date=2026-02-30&end_date=2026-03-01", "корректную начальную дату"),
            ("start_date=2026-06-12&end_date=2026-06-10", "не может быть позже"),
            ("start_date=2024-01-01&end_date=2025-01-01", "не может превышать 366 дней"),
            ("start_date=2026-06-10", "Укажите обе даты периода"),
            ("end_date=2026-06-10", "Укажите обе даты периода"),
        )
        for query, message in invalid_ranges:
            with self.subTest(query=query):
                response = client.get(f"{base_url}&{query}")
                self.assertEqual(response.status_code, 400)
                html = response.get_data(as_text=True)
                self.assertIn(message, html)
                if "start_date=2026-06-10" in query:
                    self.assertIn('value="2026-06-10"', html)
                self.assertIn(
                    f'value="{self.ids["branch_a"]}" selected',
                    html,
                )

        forbidden_url = (
            f"/branch-reports?branch_id={self.ids['branch_b']}&month=2026-06"
            "&start_date=2026-06-10&end_date=2026-06-11"
        )
        forbidden = self.client_for("employee").get(forbidden_url)
        self.assertEqual(forbidden.status_code, 403)

    def test_monthly_report_defaults_to_current_month(self):
        response = self.client_for("admin").get(
            f"/branch-reports?branch_id={self.ids['branch_a']}"
        )
        today = business_today()
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'value="{today.strftime("%Y-%m")}"',
            html,
        )

    def test_monthly_report_invalid_month_and_branch_are_reported(self):
        client = self.client_for("admin")
        invalid_month = client.get(
            f"/branch-reports?branch_id={self.ids['branch_a']}&month=2026-13"
        )
        self.assertEqual(invalid_month.status_code, 400)
        self.assertIn(
            "Укажите месяц в формате ГГГГ-ММ.",
            invalid_month.get_data(as_text=True),
        )

        invalid_branch = client.get("/branch-reports?branch_id=999999&month=2026-06")
        self.assertEqual(invalid_branch.status_code, 400)
        self.assertIn(
            "Выбранный филиал не найден.",
            invalid_branch.get_data(as_text=True),
        )

    def test_employee_cannot_request_another_branch_report(self):
        response = self.client_for("employee").get(
            f"/branch-reports?branch_id={self.ids['branch_b']}&month=2026-06"
        )
        self.assertEqual(response.status_code, 403)

    def test_monthly_report_excel_download_matches_report_values(self):
        with self.app.app_context():
            db.session.add(BranchSalesTarget(
                branch_id=self.ids["branch_a"],
                daily_target=Decimal("100.00"),
                monthly_target=Decimal("3000.00"),
            ))
            db.session.add(Sale(
                branch_id=self.ids["branch_a"],
                total_amount=Decimal("95.00"),
                discount=Decimal("10.00"),
                payment_method="cash",
                created_at=datetime(2026, 6, 12, 9, 0),
            ))
            db.session.commit()

        response = self.client_for("manager").get(
            f"/branch-reports?branch_id={self.ids['branch_a']}"
            "&month=2026-06&download=excel"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.mimetype,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertEqual(
            response.headers["Content-Disposition"],
            f'attachment; filename=branch-report-{self.ids["branch_a"]}-2026-06.xlsx',
        )
        workbook = load_workbook(BytesIO(response.data), data_only=True)
        sheet = workbook["Monthly Report"]
        self.assertEqual(sheet["A1"].value, "Alpha Analytics")
        self.assertEqual(sheet["A2"].value, datetime(2026, 6, 1))
        self.assertEqual(
            sheet["A3"].value,
            "Для прошлого месяца применена текущая дневная цель филиала.",
        )
        self.assertEqual(
            [sheet.cell(row=5, column=column).value for column in range(1, 6)],
            ["Date", "Target", "Actual", "Difference", "Completion %"],
        )

        june_10_row = 5 + 10
        self.assertEqual(sheet.cell(row=june_10_row, column=1).value, datetime(2026, 6, 10))
        self.assertEqual(sheet.cell(row=june_10_row, column=3).value, 90)
        june_12_row = 5 + 12
        self.assertEqual(sheet.cell(row=june_12_row, column=3).value, 85)
        self.assertEqual(sheet.cell(row=june_12_row, column=5).value, 0.85)
        self.assertEqual(sheet.cell(row=june_12_row, column=5).number_format, "0.00%")
        self.assertEqual(sheet.cell(row=5 + 11, column=3).value, 80)

        totals_row = 5 + 30 + 2
        self.assertEqual(sheet.cell(row=totals_row, column=1).value, "Monthly Total")
        self.assertEqual(sheet.cell(row=totals_row, column=2).value, 3000)
        self.assertEqual(sheet.cell(row=totals_row, column=3).value, 255)
        self.assertEqual(sheet.cell(row=totals_row, column=5).value, 255 / 3000)
        self.assertEqual(sheet.cell(row=totals_row, column=5).number_format, "0.00%")

    def test_monthly_report_excel_keeps_zero_visible_and_future_cells_blank(self):
        current_month = business_today().strftime("%Y-%m")
        response = self.client_for("admin").get(
            f"/branch-reports?branch_id={self.ids['branch_a']}"
            f"&month={current_month}&download=excel"
        )
        workbook = load_workbook(BytesIO(response.data), data_only=True)
        sheet = workbook["Monthly Report"]

        self.assertEqual(response.status_code, 200)
        first_day_row = 6
        self.assertEqual(sheet.cell(row=first_day_row, column=3).value, 0)
        self.assertEqual(sheet.cell(row=first_day_row, column=2).value, 15000)
        if business_today().day < 31:
            future_row = 5 + business_today().day + 1
            self.assertIsNone(sheet.cell(row=future_row, column=3).value)
            self.assertIsNone(sheet.cell(row=future_row, column=4).value)
            self.assertIsNone(sheet.cell(row=future_row, column=5).value)

    def test_monthly_report_excel_rejects_invalid_filters(self):
        client = self.client_for("admin")
        invalid_month = client.get(
            f"/branch-reports?branch_id={self.ids['branch_a']}"
            "&month=2026-13&download=excel"
        )
        self.assertEqual(invalid_month.status_code, 400)
        self.assertIn("ГГГГ-ММ", invalid_month.get_data(as_text=True))

        invalid_branch = client.get(
            "/branch-reports?branch_id=999999&month=2026-06&download=excel"
        )
        self.assertEqual(invalid_branch.status_code, 400)
        self.assertIn("Выбранный филиал не найден", invalid_branch.get_data(as_text=True))

    def test_employee_cannot_download_another_branch_excel_report(self):
        response = self.client_for("employee").get(
            f"/branch-reports?branch_id={self.ids['branch_b']}"
            "&month=2026-06&download=excel"
        )
        self.assertEqual(response.status_code, 403)

    def test_monthly_report_handles_no_available_branches(self):
        with self.app.app_context():
            employee_user = db.session.get(User, self.ids["employee"])
            employee_user.employee_id = None
            db.session.commit()
            db.session.query(Sale).delete()
            db.session.query(Employee).delete()
            db.session.query(BranchSalesTarget).delete()
            db.session.query(Branch).delete()
            db.session.commit()

        response = self.client_for("manager").get("/branch-reports")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Нет доступных филиалов для отчёта.", html)

    def test_navigation_contains_russian_entry(self):
        response = self.client_for("admin").get("/branch-analytics")
        self.assertIn("Аналитика филиалов", response.get_data(as_text=True))
        self.assertIn("Месячный отчёт по филиалу", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
