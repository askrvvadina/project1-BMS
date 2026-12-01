"""Prepare compact, authorized business data for the AI assistant."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app import db
from app.financial import (
    calculate_branch_performance,
    calculate_financial_summary,
    calculate_low_stock,
    calculate_period_sales_revenue,
)
from app.models import Branch, BranchInventory, BranchSalesTarget, Expense, ExpenseCategory, Sale, User
from app.sales_targets import DEFAULT_DAILY_TARGET
from app.branch_reports import calculate_monthly_branch_sales_comparison

ZERO = Decimal("0.00")
MAX_CONTEXT_PERIOD_DAYS = 366
EXPENSE_CATEGORY_LIMIT = 12
BRANCH_EXPENSE_CATEGORY_LIMIT = 5
LOW_STOCK_ITEM_LIMIT = 8


def _validated_date(value, field_name):
    if isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a date, not a datetime.")
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{field_name} must be an ISO date.") from error
        if parsed.isoformat() != value:
            raise ValueError(f"{field_name} must be an ISO date.")
        return parsed
    if not isinstance(value, date):
        raise ValueError(f"{field_name} must be a date.")
    return value


def _validated_branch_id(value):
    if isinstance(value, bool):
        raise ValueError("Branch ID must be a positive integer.")
    if isinstance(value, int):
        branch_id = value
    elif isinstance(value, str) and value.strip().isdigit():
        branch_id = int(value.strip())
    else:
        raise ValueError("Branch ID must be a positive integer.")
    if branch_id <= 0:
        raise ValueError("Branch ID must be a positive integer.")
    return branch_id


def _money(value):
    return format(Decimal(str(value if value is not None else ZERO)).quantize(Decimal("0.01")), ".2f")


def _date_range(start, end):
    return {"start": start.isoformat(), "end": end.isoformat(), "inclusive_days": (end - start).days + 1}


def _category_totals(category_amounts, limit):
    ranked = sorted(category_amounts.items(), key=lambda row: (-row[1], row[0]))
    other_categories = ranked[limit:]
    return {
        "by_category": [
            {"category_name": category, "recorded_total": _money(amount)}
            for category, amount in ranked[:limit]
        ],
        "other_category_count": len(other_categories),
        "other_category_total": _money(sum((amount for _, amount in other_categories), ZERO)),
    }


def _expense_breakdown(start, end, branch_ids):
    category_name = db.func.coalesce(ExpenseCategory.name, Expense.category)
    rows = db.session.query(
        Expense.branch_id, category_name, db.func.sum(Expense.amount), db.func.count(Expense.id),
    ).outerjoin(ExpenseCategory, Expense.category_id == ExpenseCategory.id).filter(
        Expense.branch_id.in_(branch_ids), Expense.date.between(start, end),
    ).group_by(Expense.branch_id, category_name).all()

    branch_amounts = defaultdict(Decimal)
    branch_counts = Counter()
    category_amounts = defaultdict(Decimal)
    branch_categories = defaultdict(dict)
    for branch_id, category, amount, count in rows:
        branch_amounts[branch_id] += amount
        branch_counts[branch_id] += count
        category_amounts[category] += amount
        branch_categories[branch_id][category] = amount

    return branch_amounts, branch_counts, category_amounts, branch_categories


def _inventory_snapshot(as_of, branches, branch_id):
    branch_ids = [branch.id for branch in branches]
    positions = dict(db.session.query(BranchInventory.branch_id, db.func.count())
        .filter(BranchInventory.branch_id.in_(branch_ids))
        .group_by(BranchInventory.branch_id).all())
    low_stock = calculate_low_stock(branch_id=branch_id) if branch_ids else []
    low_stock_counts = Counter(row["branch_id"] for row in low_stock)
    out_of_stock_counts = Counter(row["branch_id"] for row in low_stock if row["stock_quantity"] == 0)
    ranked = sorted(low_stock, key=lambda row: (
        row["stock_quantity"] != 0, row["stock_quantity"] - row["minimum_stock"],
    ))
    return {
        "snapshot_date": as_of.isoformat(),
        "by_branch": [
            {"branch_name": branch.name, "stock_positions": positions.get(branch.id, 0),
             "at_or_below_minimum": low_stock_counts[branch.id], "out_of_stock": out_of_stock_counts[branch.id]}
            for branch in branches
        ],
        "low_stock_examples": [
            {key: row[key] for key in ("branch_name", "product_name", "stock_quantity", "minimum_stock")}
            for row in ranked[:LOW_STOCK_ITEM_LIMIT]
        ],
    }


def _previous_period(start, days, branch_ids, branch_id):
    if not branch_ids or start.toordinal() <= days:
        return None
    previous_start = start - timedelta(days=days)
    previous_end = start - timedelta(days=1)
    summary = calculate_financial_summary(previous_start, previous_end, branch_id)
    sales = calculate_branch_performance(previous_start, previous_end, authorized_branch_ids=branch_ids)
    expense_query = Expense.query.filter(
        Expense.branch_id.in_(branch_ids), Expense.date.between(previous_start, previous_end),
    )
    sales_count = sum(row["sales_count"] for row in sales)
    expense_count = expense_query.count()
    return {
        "date_range": _date_range(previous_start, previous_end),
        "paid_revenue": _money(summary["actual_paid_sales"]) if sales_count else None,
        "sales_count": sales_count,
        "recorded_expenses": _money(summary["total_expenses"]) if expense_count else None,
        "expense_count": expense_count,
        "operating_result": _money(summary["operational_difference"]) if sales_count and expense_count else None,
    }


def assigned_ai_branch(actor):
    """Return the branch restriction for an active, authorized actor."""
    if actor is None or not actor.is_active or (actor.role or "").lower() not in {"admin", "manager"}:
        raise PermissionError("Only active Admin and Manager users may access AI context.")
    if actor.role.lower() == "manager" and actor.employee_id is not None:
        employee = actor.employee
        if employee is None or employee.status != "active" or employee.branch_id is None:
            raise PermissionError("The manager has no active branch assignment.")
        return employee.branch_id
    return None


def build_ai_context(actor, start_date, end_date, branch_id=None):
    """Build JSON-safe business metrics for an authorized Admin or Manager.

    ``actor`` must be a persisted User; branch scope is always derived from the
    database and a selected branch is checked against that server-side scope.
    """
    if not isinstance(actor, User) or not isinstance(actor.id, int):
        raise PermissionError("A persisted Admin or Manager is required.")
    persisted_actor = db.session.get(User, actor.id)
    assigned_branch_id = assigned_ai_branch(persisted_actor)

    period_start = _validated_date(start_date, "Start date")
    period_end = _validated_date(end_date, "End date")
    if period_start > period_end:
        raise ValueError("Start date must be on or before end date.")
    period_days = (period_end - period_start).days + 1
    if period_days > MAX_CONTEXT_PERIOD_DAYS:
        raise ValueError(f"Date range cannot exceed {MAX_CONTEXT_PERIOD_DAYS} days.")

    branches = Branch.query
    # Unassigned managers have network reporting access in BMS. A persisted
    # assignment narrows AI access and must never fall back to the network.
    if assigned_branch_id is not None:
        branches = branches.filter(Branch.id == assigned_branch_id)
        if branch_id is None:
            branch_id = assigned_branch_id

    authorized_branches = branches.order_by(Branch.name.asc(), Branch.id.asc()).all()
    if branch_id is None:
        selected_branches = authorized_branches
        scope = {"type": "network"}
    else:
        requested_branch_id = _validated_branch_id(branch_id)
        branch_by_id = {branch.id: branch for branch in authorized_branches}
        if requested_branch_id not in branch_by_id:
            raise PermissionError("The requested branch is not authorized.")
        selected_branches = [branch_by_id[requested_branch_id]]
        scope = {"type": "branch", "branch_id": requested_branch_id}

    selected_branch_ids = [branch.id for branch in selected_branches]
    selected_branch_id = selected_branch_ids[0] if scope["type"] == "branch" else None
    scope["branch_count"] = len(selected_branches)
    if selected_branches and scope["type"] == "branch":
        scope["branch_name"] = selected_branches[0].name

    financials = (
        calculate_financial_summary(
            date_from=period_start,
            date_to=period_end,
            branch_id=selected_branch_id,
        )
        if selected_branch_ids
        else {
            "actual_paid_sales": ZERO,
            "total_expenses": ZERO,
            "operational_difference": ZERO,
        }
    )
    branch_sales = calculate_branch_performance(
        date_from=period_start,
        date_to=period_end,
        authorized_branch_ids=selected_branch_ids,
    )
    sales_count = sum(row["sales_count"] for row in branch_sales)
    paid_revenue = financials["actual_paid_sales"]
    average_check = (paid_revenue / sales_count).quantize(Decimal("0.01")) if sales_count else ZERO
    branch_expenses, branch_expense_counts, expense_categories, branch_categories = _expense_breakdown(
        period_start, period_end, selected_branch_ids,
    )
    expenses = {
        "recorded_total": _money(financials["total_expenses"]),
        "recorded_count": sum(branch_expense_counts.values()),
        **_category_totals(expense_categories, EXPENSE_CATEGORY_LIMIT),
    }

    comparison = calculate_monthly_branch_sales_comparison(
        selected_branches,
        period_start.year,
        period_start.month,
        reporting_date=period_end,
        start_date=period_start,
        end_date=period_end,
    )
    sales_by_branch = {row["branch_id"]: row for row in branch_sales}
    target_rows = BranchSalesTarget.query.filter(
        BranchSalesTarget.branch_id.in_(selected_branch_ids)
    ).all() if selected_branch_ids else []
    targets_by_branch_id = {row.branch_id: row for row in target_rows}

    branch_comparisons = []
    for row in comparison["branch_rows"]:
        sales = sales_by_branch.get(row["branch_id"], {})
        configured_target = targets_by_branch_id.get(row["branch_id"])
        daily_target = Decimal(str(
            configured_target.daily_target if configured_target is not None else DEFAULT_DAILY_TARGET
        )).quantize(Decimal("0.01"))
        branch_comparisons.append({
            "branch_id": row["branch_id"],
            "branch_name": row["branch_name"],
            "paid_revenue": _money(row["actual"]),
            "sales_count": sales.get("sales_count", 0),
            "average_check": _money(sales.get("average_transaction_value", ZERO)),
            "recorded_expenses": _money(branch_expenses[row["branch_id"]]),
            "expense_count": branch_expense_counts[row["branch_id"]],
            "expense_categories": _category_totals(branch_categories[row["branch_id"]], BRANCH_EXPENSE_CATEGORY_LIMIT),
            "operating_result": _money(row["actual"] - branch_expenses[row["branch_id"]]),
            "daily_target": _money(daily_target),
            "period_target": _money(row["target"]),
            "difference": _money(row["difference"]),
            "completion_percentage": (
                _money(row["completion_percentage"])
                if row["completion_percentage"] is not None else None
            ),
        })

    period_values = (
        calculate_period_sales_revenue(
            Sale.created_at,
            "%Y-%m-%d",
            datetime.combine(period_start, time.min),
            datetime.combine(period_end + timedelta(days=1), time.min),
            selected_branch_id,
        )
        if selected_branch_ids
        else {}
    )
    daily_sales_trend = []
    current_day = period_start
    while current_day <= period_end:
        daily_sales_trend.append({
            "date": current_day.isoformat(),
            "paid_revenue": _money(period_values.get(current_day.isoformat(), ZERO)),
        })
        current_day += timedelta(days=1)

    network_targets = comparison["network_totals"]
    daily_target_total = sum(
        (Decimal(row["daily_target"]) for row in branch_comparisons), ZERO
    ).quantize(Decimal("0.01"))
    limitations = [
        "Historical targets are based on currently configured daily targets applied to each requested period day.",
        "Expenses include only amounts recorded in the system; unrecorded costs are not represented.",
        "Expense category lists show the largest categories and sum the remaining categories separately.",
        "Оплаченная выручка минус зарегистрированные расходы. Для расчёта прибыли или убытка "
        "нужны полная себестоимость, налоги и прочие расходы.",
        "The comparison period immediately precedes the reporting period and has the same number of days.",
        "Inventory is a current snapshot. Its low-stock examples are a sample, not an exhaustive list.",
    ]
    if not selected_branches:
        limitations.append("No branches are currently configured in the authorized network scope.")
    if any(branch.id not in targets_by_branch_id for branch in selected_branches):
        limitations.append("Branches without a saved target use the configured default daily target.")

    return {
        "date_range": _date_range(period_start, period_end),
        "scope": scope,
        "sales": {
            "paid_revenue": _money(paid_revenue),
            "sales_count": sales_count,
            "average_check": _money(average_check),
        },
        "targets": {
            "basis": "currently_configured_daily_targets_applied_to_requested_period",
            "daily_target": _money(daily_target_total),
            "period_target": _money(network_targets["target"]),
            "actual_sales": _money(network_targets["actual"]),
            "difference": _money(network_targets["difference"]),
            "completion_percentage": (
                _money(network_targets["completion_percentage"])
                if network_targets["completion_percentage"] is not None else None
            ),
        },
        "expenses": expenses,
        "operating_result": _money(financials["operational_difference"]),
        "previous_period": _previous_period(period_start, period_days, selected_branch_ids, selected_branch_id),
        "inventory": _inventory_snapshot(date.today(), selected_branches, selected_branch_id),
        "branch_comparisons": branch_comparisons,
        "daily_sales_trend": daily_sales_trend,
        "data_limitations": limitations,
    }
