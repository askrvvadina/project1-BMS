import calendar
from io import BytesIO
from datetime import date, datetime, timedelta
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.financial import calculate_branch_performance, calculate_period_sales_revenue
from app.reporting_dates import business_today, validate_reporting_period
from app.sales_targets import (
    DEFAULT_DAILY_TARGET,
    calculate_monthly_sales_target,
    calculate_target_progress,
)

ZERO = Decimal("0.00")


def _monthly_totals(monthly_target, monthly_actual):
    monthly_target = Decimal(str(monthly_target)).quantize(Decimal("0.01"))
    monthly_actual = Decimal(str(monthly_actual)).quantize(Decimal("0.01"))
    monthly_progress = calculate_target_progress(monthly_target, monthly_actual)
    return {
        "target": monthly_target,
        "actual": monthly_actual,
        "difference": (monthly_actual - monthly_target).quantize(Decimal("0.01")),
        "completion_percentage": monthly_progress["achievement_percentage"],
    }


def resolve_report_period(year, month, start_date=None, end_date=None):
    if start_date is None and end_date is None:
        period_start = date(year, month, 1)
        period_end = date(year, month, calendar.monthrange(year, month)[1])
        validate_reporting_period(period_start, period_end)
        return period_start, period_end, False
    if not isinstance(start_date, date) or isinstance(start_date, datetime):
        raise ValueError("Start date must be a date.")
    if not isinstance(end_date, date) or isinstance(end_date, datetime):
        raise ValueError("End date must be a date.")
    validate_reporting_period(start_date, end_date)
    return start_date, end_date, True


def _period_target(daily_target, period_start, period_end):
    number_of_days = (period_end - period_start).days + 1
    if (
        period_start.day == 1
        and period_start.year == period_end.year
        and period_start.month == period_end.month
        and period_end.day == calendar.monthrange(period_end.year, period_end.month)[1]
    ):
        return calculate_monthly_sales_target(
            daily_target, period_start.year, period_start.month
        )
    return (daily_target * number_of_days).quantize(Decimal("0.01"))


def build_monthly_branch_sales_workbook(report, current_date=None):
    """Serialize report data as a formatted Excel workbook."""
    current_date = current_date or business_today()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Monthly Report"
    sheet["A1"] = report["branch"]["name"]
    sheet["A1"].data_type = "s"
    sheet["A1"].font = Font(bold=True, size=14)
    if report.get("is_custom_period"):
        sheet["A2"] = report["period_start"]
        sheet["A2"].number_format = "yyyy-mm-dd"
        sheet["B2"] = report["period_end"]
        sheet["B2"].number_format = "yyyy-mm-dd"
    else:
        sheet["A2"] = date(report["year"], report["month"], 1)
        sheet["A2"].number_format = "mmmm yyyy"

    if (
        report["period_start"] < current_date
        if report.get("is_custom_period")
        else (report["year"], report["month"]) < (current_date.year, current_date.month)
    ):
        sheet["A3"] = (
            "Для выбранного периода применена текущая дневная цель филиала."
            if report.get("is_custom_period")
            else "Для прошлого месяца применена текущая дневная цель филиала."
        )

    headers = ("Date", "Target", "Actual", "Difference", "Completion %")
    header_row = 5
    for column, title in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column, value=title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="176B45")

    for row_number, row in enumerate(report["daily_rows"], start=header_row + 1):
        sheet.cell(row=row_number, column=1, value=row["date"])
        sheet.cell(row=row_number, column=1).number_format = "yyyy-mm-dd"
        for column, key in enumerate(
            ("target", "actual", "difference", "completion_percentage"),
            start=2,
        ):
            value = row[key]
            if key == "completion_percentage" and value is not None:
                value = value / Decimal("100")
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.number_format = "0.00%" if key == "completion_percentage" else "0.00"

    totals_row = header_row + len(report["daily_rows"]) + 2
    total_label = "Period Total" if report.get("is_custom_period") else "Monthly Total"
    sheet.cell(row=totals_row, column=1, value=total_label).font = Font(bold=True)
    totals = report["monthly_totals"]
    for column, key in enumerate(
        ("target", "actual", "difference", "completion_percentage"),
        start=2,
    ):
        value = totals[key]
        if key == "completion_percentage" and value is not None:
            value = value / Decimal("100")
        cell = sheet.cell(row=totals_row, column=column, value=value)
        cell.font = Font(bold=True)
        cell.number_format = "0.00%" if key == "completion_percentage" else "0.00"

    for column, width in enumerate((16, 16, 16, 16, 20), start=1):
        sheet.column_dimensions[chr(64 + column)].width = width
    sheet.freeze_panes = f"A{header_row + 1}"

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


def build_monthly_branch_comparison_workbook(report, current_date=None):
    """Serialize a network comparison as a formatted Excel workbook."""
    current_date = current_date or business_today()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Branch Comparison"
    sheet["A1"] = "Monthly Branch Comparison"
    sheet["A1"].font = Font(bold=True, size=14)
    if report.get("is_custom_period"):
        sheet["A2"] = report["period_start"]
        sheet["A2"].number_format = "yyyy-mm-dd"
        sheet["B2"] = report["period_end"]
        sheet["B2"].number_format = "yyyy-mm-dd"
    else:
        sheet["A2"] = date(report["year"], report["month"], 1)
        sheet["A2"].number_format = "mmmm yyyy"

    if (
        report["period_start"] < current_date
        if report.get("is_custom_period")
        else (report["year"], report["month"]) < (current_date.year, current_date.month)
    ):
        sheet["A3"] = (
            "Для выбранного периода применена текущая дневная цель каждого филиала."
            if report.get("is_custom_period")
            else "Для прошлого месяца применена текущая дневная цель филиала."
        )

    headers = (
        ("Branch", "Period Target", "Period Actual", "Difference", "Completion %")
        if report.get("is_custom_period")
        else ("Branch", "Monthly Target", "Monthly Actual", "Difference", "Completion %")
    )
    header_row = 5
    for column, title in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column, value=title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="176B45")

    for row_number, row in enumerate(report["branch_rows"], start=header_row + 1):
        sheet.cell(row=row_number, column=1, value=row["branch_name"]).data_type = "s"
        for column, key in enumerate(
            ("target", "actual", "difference", "completion_percentage"),
            start=2,
        ):
            value = row[key]
            if key == "completion_percentage" and value is not None:
                value = value / Decimal("100")
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.number_format = "0.00%" if key == "completion_percentage" else "0.00"

    totals_row = header_row + len(report["branch_rows"]) + 1
    sheet.cell(row=totals_row, column=1, value=report["total_label"]).font = Font(bold=True)
    for column, key in enumerate(
        ("target", "actual", "difference", "completion_percentage"),
        start=2,
    ):
        value = report["network_totals"][key]
        if key == "completion_percentage" and value is not None:
            value = value / Decimal("100")
        cell = sheet.cell(row=totals_row, column=column, value=value)
        cell.font = Font(bold=True)
        cell.number_format = "0.00%" if key == "completion_percentage" else "0.00"

    for column, width in enumerate((30, 18, 18, 18, 20), start=1):
        sheet.column_dimensions[chr(64 + column)].width = width
    sheet.freeze_panes = f"A{header_row + 1}"

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


def calculate_monthly_branch_sales_comparison(
    branches,
    year,
    month,
    reporting_date=None,
    start_date=None,
    end_date=None,
):
    """Calculate monthly target performance for an authorized branch collection."""
    from app import models

    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        raise ValueError("Year must be between 1 and 9999.")
    if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
        raise ValueError("Month must be between 1 and 12.")
    if reporting_date is None:
        reporting_date = business_today()
    if not isinstance(reporting_date, date) or isinstance(reporting_date, datetime):
        raise ValueError("Reporting date must be a date.")
    period_start, period_end, is_custom_period = resolve_report_period(
        year, month, start_date, end_date
    )

    branches = sorted(branches, key=lambda branch: (branch.name, branch.id))
    branch_ids = [branch.id for branch in branches]
    target_records = models.BranchSalesTarget.query.filter(
        models.BranchSalesTarget.branch_id.in_(branch_ids)
    ).all() if branch_ids else []
    targets_by_branch_id = {
        target.branch_id: target for target in target_records
    }

    elapsed_end = min(period_end, reporting_date)
    actual_by_branch_id = {}
    if branch_ids and elapsed_end >= period_start:
        performance = calculate_branch_performance(
            date_from=period_start,
            date_to=elapsed_end,
            authorized_branch_ids=branch_ids,
        )
        actual_by_branch_id = {
            row["branch_id"]: row["actual_paid_revenue"]
            for row in performance
        }

    branch_rows, network_totals = summarize_branch_targets(
        branches, targets_by_branch_id, actual_by_branch_id, period_start, period_end,
    )
    return {
        "year": year,
        "month": month,
        "reporting_date": reporting_date,
        "period_start": period_start,
        "period_end": period_end,
        "is_custom_period": is_custom_period,
        "target_basis": "current_daily_target_applied_to_requested_month",
        "branch_rows": branch_rows,
        "total_label": "Network Total",
        "network_totals": network_totals,
    }


def summarize_branch_targets(branches, targets_by_branch_id, actual_by_branch_id, period_start, period_end):
    """Summarize already-authorized branch figures without re-querying them."""
    branch_rows = []
    for branch in branches:
        target_record = targets_by_branch_id.get(branch.id)
        daily_target = Decimal(str(
            target_record.daily_target
            if target_record is not None
            else DEFAULT_DAILY_TARGET
        )).quantize(Decimal("0.01"))
        monthly_target = _period_target(daily_target, period_start, period_end)
        monthly_actual = Decimal(str(
            actual_by_branch_id.get(branch.id, ZERO)
        )).quantize(Decimal("0.01"))
        branch_rows.append({
            "branch_id": branch.id,
            "branch_name": branch.name,
            **_monthly_totals(monthly_target, monthly_actual),
        })

    total_target = sum(
        (row["target"] for row in branch_rows), ZERO
    ).quantize(Decimal("0.01"))
    total_actual = sum(
        (row["actual"] for row in branch_rows), ZERO
    ).quantize(Decimal("0.01"))
    return branch_rows, _monthly_totals(total_target, total_actual)


def calculate_monthly_branch_sales_report(
    branch_id,
    year,
    month,
    reporting_date=None,
    start_date=None,
    end_date=None,
):
    """Build daily and monthly sales-target metrics for one branch."""
    from app import db, models

    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        raise ValueError("Year must be between 1 and 9999.")
    if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
        raise ValueError("Month must be between 1 and 12.")
    if reporting_date is None:
        reporting_date = business_today()
    if not isinstance(reporting_date, date) or isinstance(reporting_date, datetime):
        raise ValueError("Reporting date must be a date.")
    period_start, period_end, is_custom_period = resolve_report_period(
        year, month, start_date, end_date
    )

    branch = db.session.get(models.Branch, branch_id)
    if branch is None:
        raise ValueError(f"Branch {branch_id} does not exist.")

    target_record = models.BranchSalesTarget.query.filter_by(
        branch_id=branch.id
    ).one_or_none()
    daily_target = (
        target_record.daily_target if target_record is not None else DEFAULT_DAILY_TARGET
    )
    daily_target = Decimal(str(daily_target)).quantize(Decimal("0.01"))
    monthly_target = _period_target(daily_target, period_start, period_end)

    elapsed_end = min(period_end, reporting_date)

    actual_by_date = {}
    if elapsed_end >= period_start:
        period_values = calculate_period_sales_revenue(
            "%Y-%m-%d", period_start, elapsed_end, branch.id,
        )
        actual_by_date = {
            date.fromisoformat(day): amount.quantize(Decimal("0.01"))
            for day, amount in period_values.items()
        }

    rows = []
    monthly_actual = ZERO
    for day_offset in range((period_end - period_start).days + 1):
        report_day = period_start + timedelta(days=day_offset)
        if report_day > reporting_date:
            actual = None
            difference = None
            completion_percentage = None
        else:
            actual = actual_by_date.get(report_day, ZERO)
            difference = (actual - daily_target).quantize(Decimal("0.01"))
            completion_percentage = calculate_target_progress(
                daily_target, actual
            )["achievement_percentage"]
            monthly_actual += actual

        rows.append({
            "date": report_day,
            "target": daily_target,
            "actual": actual,
            "difference": difference,
            "completion_percentage": completion_percentage,
        })

    monthly_actual = monthly_actual.quantize(Decimal("0.01"))
    return {
        "branch": {"id": branch.id, "name": branch.name},
        "year": year,
        "month": month,
        "reporting_date": reporting_date,
        "period_start": period_start,
        "period_end": period_end,
        "is_custom_period": is_custom_period,
        "target_basis": "current_daily_target_applied_to_requested_month",
        "target_source": "configured" if target_record is not None else "default",
        "daily_target": daily_target,
        "daily_rows": rows,
        "monthly_totals": _monthly_totals(monthly_target, monthly_actual),
    }
