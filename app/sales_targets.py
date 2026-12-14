import calendar
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy.exc import IntegrityError

from app import db
from app.audit import add_audit
from app.models import Branch, BranchSalesTarget, User
from app.reporting_dates import business_today

DEFAULT_DAILY_TARGET = Decimal("15000.00")
DEFAULT_MONTHLY_TARGET = Decimal("450000.00")
MAX_TARGET = Decimal("9999999999.99")


def calendar_days_in_month(year, month):
    return calendar.monthrange(year, month)[1]


def calculate_monthly_sales_target(daily_target, year, month):
    daily_target = Decimal(str(daily_target if daily_target is not None else 0)).quantize(Decimal("0.01"))
    return (daily_target * calendar_days_in_month(year, month)).quantize(Decimal("0.01"))


def calculate_required_daily_sales(monthly_target, monthly_actual, current_date):
    monthly_target = Decimal(str(monthly_target if monthly_target is not None else 0)).quantize(Decimal("0.01"))
    monthly_actual = Decimal(str(monthly_actual if monthly_actual is not None else 0)).quantize(Decimal("0.01"))
    remaining_target = max(monthly_target - monthly_actual, Decimal("0.00"))
    days_in_month = calendar_days_in_month(current_date.year, current_date.month)
    remaining_days = max(days_in_month - current_date.day + 1, 0)
    if remaining_days == 0:
        return Decimal("0.00")
    return (remaining_target / Decimal(remaining_days)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_sales_target(value, field_name="Sales target"):
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a valid non-negative decimal amount.")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError, AttributeError) as error:
        raise ValueError(f"{field_name} must be a valid decimal amount.") from error

    if not amount.is_finite():
        raise ValueError(f"{field_name} must be finite.")
    if amount < 0:
        raise ValueError(f"{field_name} must be non-negative.")
    if amount > MAX_TARGET:
        raise ValueError(f"{field_name} exceeds Numeric(12, 2) precision.")

    try:
        quantized = amount.quantize(Decimal("0.01"))
    except InvalidOperation as error:
        raise ValueError(f"{field_name} must have at most two decimal places.") from error
    if quantized != amount:
        raise ValueError(f"{field_name} must have at most two decimal places.")
    return quantized


def get_branch_sales_targets(branch_id, create_defaults=False):
    branch = db.session.get(Branch, branch_id)
    if branch is None:
        raise ValueError("Branch does not exist.")

    targets = BranchSalesTarget.query.filter_by(branch_id=branch.id).one_or_none()
    if targets is None and create_defaults:
        targets = BranchSalesTarget(
            branch_id=branch.id,
            daily_target=DEFAULT_DAILY_TARGET,
            monthly_target=DEFAULT_MONTHLY_TARGET,
        )
        db.session.add(targets)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            targets = BranchSalesTarget.query.filter_by(branch_id=branch.id).one()
    return targets


def calculate_target_progress(target, actual_revenue):
    """Calculate achievement percentage and remaining amount for a target."""
    target = Decimal(str(target if target is not None else 0)).quantize(Decimal("0.01"))
    actual_revenue = Decimal(str(actual_revenue if actual_revenue is not None else 0)).quantize(Decimal("0.01"))
    if target <= 0:
        return {
            "achievement_percentage": None,
            "remaining_amount": target,
            "is_unset": True,
        }
    achievement = ((actual_revenue / target) * Decimal("100")).quantize(Decimal("0.01"))
    return {
        "achievement_percentage": achievement,
        "remaining_amount": max(target - actual_revenue, Decimal("0.00")),
        "is_unset": False,
    }


def calculate_branch_target_progress(branch_ids, current_date=None):
    """Calculate current-day and current-month progress for an authorized scope."""
    from app.financial import calculate_branch_performance, calculate_daily_sales_charts_by_branch

    current_date = current_date or business_today()
    month_start = current_date.replace(day=1)
    days_in_month = calendar_days_in_month(current_date.year, current_date.month)
    if branch_ids is None or not branch_ids:
        return []

    daily = {
        row["branch_id"]: row["actual_paid_revenue"]
        for row in calculate_branch_performance(
            date_from=current_date,
            date_to=current_date,
            authorized_branch_ids=branch_ids,
        )
    }
    monthly = {
        row["branch_id"]: row["actual_paid_revenue"]
        for row in calculate_branch_performance(
            date_from=month_start,
            date_to=current_date,
            authorized_branch_ids=branch_ids,
        )
    }

    target_rows = BranchSalesTarget.query.filter(
        BranchSalesTarget.branch_id.in_(branch_ids)
    ).all()
    targets_by_branch_id = {targets.branch_id: targets for targets in target_rows}
    branches = Branch.query.filter(Branch.id.in_(branch_ids)).order_by(Branch.name.asc()).all()
    trends = calculate_daily_sales_charts_by_branch([branch.id for branch in branches], month_start, current_date)

    results = []
    for branch in branches:
        targets = targets_by_branch_id.get(branch.id)
        if targets is None:
            daily_target = DEFAULT_DAILY_TARGET
        else:
            daily_target = targets.daily_target
        monthly_target = calculate_monthly_sales_target(
            daily_target, current_date.year, current_date.month
        )
        daily_actual = daily.get(branch.id, Decimal("0.00"))
        monthly_actual = monthly.get(branch.id, Decimal("0.00"))
        daily_progress = calculate_target_progress(daily_target, daily_actual)
        monthly_progress = calculate_target_progress(monthly_target, monthly_actual)
        remaining_target = max(monthly_target - monthly_actual, Decimal("0.00"))
        required_daily = calculate_required_daily_sales(monthly_target, monthly_actual, current_date)
        trend = trends[branch.id]
        cumulative_actual = Decimal("0.00")
        actual_trend = []
        planned_trend = []
        labels = []
        elapsed_day = 0
        for label, value in zip(trend["labels"], trend["values"]):
            elapsed_day += 1
            labels.append(label)
            cumulative_actual += Decimal(str(value)).quantize(Decimal("0.01"))
            actual_trend.append(float(cumulative_actual))
            planned_trend.append(float((daily_target * elapsed_day).quantize(Decimal("0.01"))))
        future_labels = []
        for offset in range(current_date.day, days_in_month):
            future_date = month_start + timedelta(days=offset)
            future_labels.append(future_date.strftime("%d.%m"))
            actual_trend.append(None)
            planned_trend.append(float((daily_target * (offset + 1)).quantize(Decimal("0.01"))))
        results.append({
            "branch_id": branch.id,
            "branch_name": branch.name,
            "daily_target": daily_target,
            "daily_revenue": daily_actual,
            "daily_deviation": daily_actual - daily_target,
            "daily_achievement_percentage": daily_progress["achievement_percentage"],
            "daily_remaining_amount": daily_progress["remaining_amount"],
            "daily_is_unset": daily_progress["is_unset"],
            "monthly_target": monthly_target,
            "monthly_revenue": monthly_actual,
            "monthly_deviation": monthly_actual - monthly_target,
            "monthly_achievement_percentage": monthly_progress["achievement_percentage"],
            "monthly_remaining_amount": monthly_progress["remaining_amount"],
            "monthly_is_unset": monthly_progress["is_unset"],
            "remaining_monthly_target": remaining_target,
            "required_daily_sales": required_daily,
            "remaining_calendar_days": max(days_in_month - current_date.day + 1, 0),
            "trend_labels": labels + future_labels,
            "trend_actual": actual_trend,
            "trend_planned": planned_trend,
        })
    return results


def update_branch_sales_targets(branch_id, daily_target, monthly_target=None, actor=None):
    if not isinstance(actor, User) or (actor.role or "").lower() != "admin":
        raise PermissionError("Only administrators can modify branch sales targets.")

    branch = db.session.get(Branch, branch_id)
    if branch is None:
        raise ValueError("Branch does not exist.")

    daily_target = validate_sales_target(daily_target, "Daily sales target")
    if db.engine.dialect.name == "sqlite":
        # Serialize first-time creation and take the before value under the write lock.
        connection = db.session.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    targets = get_branch_sales_targets(branch.id)
    old_daily_target = targets.daily_target if targets is not None else DEFAULT_DAILY_TARGET
    if targets is None:
        targets = BranchSalesTarget(branch_id=branch.id)
        db.session.add(targets)
    targets.daily_target = daily_target
    # Keep the legacy column synchronized, but never use it for calculations.
    today = business_today()
    targets.monthly_target = calculate_monthly_sales_target(daily_target, today.year, today.month)
    if old_daily_target != daily_target:
        db.session.flush()
        add_audit(actor, "branch_target_changed", "branch_sales_target", targets.id, branch_id=branch.id,
                  before={"daily_target": old_daily_target}, after={"daily_target": daily_target})
    db.session.commit()
    return targets
