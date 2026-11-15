import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook

from app import create_app, db
from app.branch_reports import (
    build_monthly_branch_comparison_workbook,
    calculate_monthly_branch_sales_comparison,
    calculate_monthly_branch_sales_report,
)
from app.models import Branch, BranchSalesTarget, Sale
from app.sales_targets import DEFAULT_DAILY_TARGET


class MonthlyBranchSalesReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "branch-reports.sqlite"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "branch-report-tests",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path.as_posix()}",
        })
        with self.app.app_context():
            db.create_all()
            self.branch = Branch(name="Report Branch", address="Report address")
            db.session.add(self.branch)
            db.session.flush()
            self.branch_id = self.branch.id
            db.session.add(BranchSalesTarget(
                branch_id=self.branch_id,
                daily_target=Decimal("10.00"),
                monthly_target=Decimal("999.00"),
            ))
            db.session.add_all([
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("10.00"),
                    discount=Decimal("2.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 6, 1, 9, 0),
                ),
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("7.00"),
                    discount=Decimal("2.00"),
                    payment_method="card",
                    created_at=datetime(2026, 6, 3, 12, 0),
                ),
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("100.00"),
                    discount=Decimal("0.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 5, 31, 23, 59),
                ),
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("100.00"),
                    discount=Decimal("0.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 7, 1, 0, 0),
                ),
            ])
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def test_daily_rows_apply_discount_fill_elapsed_days_and_leave_future_unset(self):
        with self.app.app_context():
            report = calculate_monthly_branch_sales_report(
                self.branch_id, 2026, 6, reporting_date=date(2026, 6, 3)
            )

        self.assertEqual(report["branch"], {"id": self.branch_id, "name": "Report Branch"})
        self.assertEqual(
            report["target_basis"],
            "current_daily_target_applied_to_requested_month",
        )
        self.assertEqual(report["target_source"], "configured")
        self.assertEqual(len(report["daily_rows"]), 30)

        first, no_sale, third, future = (
            report["daily_rows"][0],
            report["daily_rows"][1],
            report["daily_rows"][2],
            report["daily_rows"][3],
        )
        self.assertEqual(first, {
            "date": date(2026, 6, 1),
            "target": Decimal("10.00"),
            "actual": Decimal("8.00"),
            "difference": Decimal("-2.00"),
            "completion_percentage": Decimal("80.00"),
        })
        self.assertEqual(no_sale["date"], date(2026, 6, 2))
        self.assertEqual(no_sale["actual"], Decimal("0.00"))
        self.assertEqual(no_sale["difference"], Decimal("-10.00"))
        self.assertEqual(no_sale["completion_percentage"], Decimal("0.00"))
        self.assertEqual(third["actual"], Decimal("5.00"))
        self.assertEqual(future["target"], Decimal("10.00"))
        self.assertIsNone(future["actual"])
        self.assertIsNone(future["difference"])
        self.assertIsNone(future["completion_percentage"])

        self.assertEqual(report["monthly_totals"], {
            "target": Decimal("300.00"),
            "actual": Decimal("13.00"),
            "difference": Decimal("-287.00"),
            "completion_percentage": Decimal("4.33"),
        })

    def test_month_end_sale_is_included_and_next_month_sale_is_excluded(self):
        with self.app.app_context():
            db.session.add_all([
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("15.00"),
                    discount=Decimal("0.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 6, 30, 23, 59, 59),
                ),
            ])
            db.session.commit()
            report = calculate_monthly_branch_sales_report(
                self.branch_id, 2026, 6, reporting_date=date(2026, 7, 2)
            )

        last_day = report["daily_rows"][-1]
        self.assertEqual(last_day["date"], date(2026, 6, 30))
        self.assertEqual(last_day["actual"], Decimal("15.00"))
        self.assertEqual(report["monthly_totals"]["actual"], Decimal("28.00"))

    def test_zero_target_preserves_unset_completion_and_default_source(self):
        with self.app.app_context():
            target = BranchSalesTarget.query.filter_by(branch_id=self.branch_id).one()
            target.daily_target = Decimal("0.00")
            target.monthly_target = Decimal("0.00")
            db.session.commit()
            report = calculate_monthly_branch_sales_report(
                self.branch_id, 2026, 6, reporting_date=date(2026, 6, 1)
            )

        self.assertEqual(report["target_source"], "configured")
        self.assertIsNone(report["daily_rows"][0]["completion_percentage"])
        self.assertEqual(report["daily_rows"][0]["difference"], Decimal("8.00"))
        self.assertIsNone(report["daily_rows"][1]["completion_percentage"])
        self.assertIsNone(report["monthly_totals"]["completion_percentage"])
        self.assertEqual(report["monthly_totals"]["target"], Decimal("0.00"))

    def test_missing_target_uses_default_and_identifies_default_source(self):
        with self.app.app_context():
            BranchSalesTarget.query.filter_by(branch_id=self.branch_id).delete()
            db.session.commit()
            report = calculate_monthly_branch_sales_report(
                self.branch_id, 2026, 2, reporting_date=date(2026, 3, 1)
            )

        self.assertEqual(report["target_source"], "default")
        self.assertEqual(report["daily_target"], DEFAULT_DAILY_TARGET)
        self.assertEqual(report["monthly_totals"]["target"], Decimal("420000.00"))

    def test_past_month_uses_the_currently_configured_daily_target(self):
        with self.app.app_context():
            report = calculate_monthly_branch_sales_report(
                self.branch_id, 2026, 6, reporting_date=date(2026, 7, 10)
            )

        self.assertEqual(
            report["target_basis"],
            "current_daily_target_applied_to_requested_month",
        )
        self.assertEqual(report["daily_target"], Decimal("10.00"))
        self.assertEqual(report["monthly_totals"]["target"], Decimal("300.00"))

    def test_invalid_month_and_unknown_branch_are_rejected(self):
        with self.app.app_context():
            with self.assertRaisesRegex(ValueError, "Month must be between 1 and 12"):
                calculate_monthly_branch_sales_report(
                    self.branch_id, 2026, 13, reporting_date=date(2026, 6, 1)
                )
            with self.assertRaisesRegex(ValueError, "Branch 999 does not exist"):
                calculate_monthly_branch_sales_report(
                    999, 2026, 6, reporting_date=date(2026, 6, 1)
                )

    def test_comparison_totals_use_authorized_monthly_actuals_and_weighted_completion(self):
        with self.app.app_context():
            zero_branch = Branch(name="A Zero", address="Zero address")
            overachieving_branch = Branch(name="Z Overachiever", address="Over address")
            db.session.add_all([zero_branch, overachieving_branch])
            db.session.flush()
            db.session.add_all([
                BranchSalesTarget(
                    branch_id=zero_branch.id,
                    daily_target=Decimal("0.00"),
                    monthly_target=Decimal("0.00"),
                ),
                BranchSalesTarget(
                    branch_id=overachieving_branch.id,
                    daily_target=Decimal("1.00"),
                    monthly_target=Decimal("1.00"),
                ),
                Sale(
                    branch_id=overachieving_branch.id,
                    total_amount=Decimal("120.00"),
                    discount=Decimal("20.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 6, 3, 12, 0),
                ),
                Sale(
                    branch_id=overachieving_branch.id,
                    total_amount=Decimal("500.00"),
                    discount=Decimal("0.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 6, 4, 12, 0),
                ),
            ])
            db.session.commit()
            report_branches = [
                db.session.get(Branch, self.branch_id),
                zero_branch,
                overachieving_branch,
            ]

            report = calculate_monthly_branch_sales_comparison(
                report_branches,
                2026,
                6,
                reporting_date=date(2026, 6, 3),
            )

        self.assertEqual(
            [row["branch_name"] for row in report["branch_rows"]],
            ["A Zero", "Report Branch", "Z Overachiever"],
        )
        zero_row, regular_row, overachieving_row = report["branch_rows"]
        self.assertEqual(zero_row["actual"], Decimal("0.00"))
        self.assertIsNone(zero_row["completion_percentage"])
        self.assertEqual(regular_row["actual"], Decimal("13.00"))
        self.assertEqual(regular_row["target"], Decimal("300.00"))
        self.assertEqual(overachieving_row["actual"], Decimal("100.00"))
        self.assertEqual(overachieving_row["difference"], Decimal("70.00"))
        self.assertEqual(overachieving_row["completion_percentage"], Decimal("333.33"))
        self.assertEqual(report["network_totals"], {
            "target": Decimal("330.00"),
            "actual": Decimal("113.00"),
            "difference": Decimal("-217.00"),
            "completion_percentage": Decimal("34.24"),
        })

    def test_comparison_workbook_contains_comparison_rows_and_network_total(self):
        with self.app.app_context():
            report = calculate_monthly_branch_sales_comparison(
                [db.session.get(Branch, self.branch_id)],
                2026,
                6,
                reporting_date=date(2026, 7, 1),
            )
            workbook_data = build_monthly_branch_comparison_workbook(
                report, current_date=date(2026, 7, 1)
            )

        sheet = load_workbook(BytesIO(workbook_data.getvalue()), data_only=True)[
            "Branch Comparison"
        ]
        self.assertEqual(
            [sheet.cell(row=5, column=column).value for column in range(1, 6)],
            ["Branch", "Monthly Target", "Monthly Actual", "Difference", "Completion %"],
        )
        self.assertEqual(sheet.cell(row=6, column=1).value, "Report Branch")
        self.assertEqual(sheet.cell(row=6, column=2).value, 300)
        self.assertEqual(sheet.cell(row=6, column=3).value, 13)
        self.assertEqual(sheet.cell(row=6, column=5).number_format, "0.00%")
        self.assertEqual(sheet.cell(row=7, column=1).value, "Network Total")
        self.assertEqual(sheet.cell(row=7, column=5).value, 0.0433)

    def test_custom_range_includes_both_boundaries_and_crosses_months(self):
        with self.app.app_context():
            db.session.add_all([
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("10.00"),
                    discount=Decimal("2.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 6, 30, 23, 59, 59),
                ),
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("20.00"),
                    discount=Decimal("5.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 7, 2, 0, 0),
                ),
                Sale(
                    branch_id=self.branch_id,
                    total_amount=Decimal("50.00"),
                    discount=Decimal("0.00"),
                    payment_method="cash",
                    created_at=datetime(2026, 7, 3, 0, 0),
                ),
            ])
            db.session.commit()
            report = calculate_monthly_branch_sales_report(
                self.branch_id,
                2026,
                6,
                reporting_date=date(2026, 7, 2),
                start_date=date(2026, 6, 30),
                end_date=date(2026, 7, 2),
            )

        self.assertEqual(
            [row["date"] for row in report["daily_rows"]],
            [date(2026, 6, 30), date(2026, 7, 1), date(2026, 7, 2)],
        )
        self.assertEqual(
            [row["actual"] for row in report["daily_rows"]],
            [Decimal("8.00"), Decimal("100.00"), Decimal("15.00")],
        )
        self.assertEqual(report["monthly_totals"], {
            "target": Decimal("30.00"),
            "actual": Decimal("123.00"),
            "difference": Decimal("93.00"),
            "completion_percentage": Decimal("410.00"),
        })

    def test_custom_range_marks_future_days_unset_and_zero_target_completion_unset(self):
        with self.app.app_context():
            target = BranchSalesTarget.query.filter_by(branch_id=self.branch_id).one()
            target.daily_target = Decimal("0.00")
            target.monthly_target = Decimal("0.00")
            db.session.commit()
            report = calculate_monthly_branch_sales_report(
                self.branch_id,
                2026,
                8,
                reporting_date=date(2026, 8, 1),
                start_date=date(2026, 8, 1),
                end_date=date(2026, 8, 3),
            )

        self.assertEqual(report["monthly_totals"]["target"], Decimal("0.00"))
        self.assertIsNone(report["monthly_totals"]["completion_percentage"])
        self.assertIsNone(report["daily_rows"][1]["actual"])
        self.assertIsNone(report["daily_rows"][1]["difference"])
        self.assertIsNone(report["daily_rows"][1]["completion_percentage"])

    def test_custom_range_validation_rejects_reversed_or_missing_bounds(self):
        with self.app.app_context():
            with self.assertRaisesRegex(ValueError, "End date must be a date"):
                calculate_monthly_branch_sales_report(
                    self.branch_id, 2026, 6, start_date=date(2026, 6, 2)
                )
            with self.assertRaisesRegex(ValueError, "on or before"):
                calculate_monthly_branch_sales_report(
                    self.branch_id,
                    2026,
                    6,
                    start_date=date(2026, 6, 3),
                    end_date=date(2026, 6, 2),
                )
            with self.assertRaisesRegex(ValueError, "cannot exceed 366 days"):
                calculate_monthly_branch_sales_report(
                    self.branch_id,
                    2026,
                    6,
                    start_date=date(2024, 1, 1),
                    end_date=date(2025, 1, 1),
                )
            max_length_report = calculate_monthly_branch_sales_report(
                self.branch_id,
                2024,
                1,
                reporting_date=date(2024, 12, 31),
                start_date=date(2024, 1, 1),
                end_date=date(2024, 12, 31),
            )
            self.assertEqual(len(max_length_report["daily_rows"]), 366)


if __name__ == "__main__":
    unittest.main()
