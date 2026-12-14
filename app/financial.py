from datetime import timedelta, date
from decimal import Decimal

from sqlalchemy import and_
from app.reporting_dates import BUSINESS_UTC_OFFSET_HOURS, business_today, sale_date_conditions

ZERO = Decimal("0.00")


def calculate_financial_summary(date_from=None, date_to=None, branch_id=None):
    """Calculate reusable operational totals for the selected period and branch."""
    from app import models

    sales_query = models.Sale.query.filter(*sale_date_conditions(models.Sale.created_at, date_from, date_to))
    if branch_id is not None:
        sales_query = sales_query.filter(models.Sale.branch_id == branch_id)

    gross_sales = ZERO
    loyalty_discounts = ZERO
    sales_count = 0
    for total_amount, discount in sales_query.with_entities(
        models.Sale.total_amount,
        models.Sale.discount,
    ).yield_per(2000):
        gross_sales += total_amount if total_amount is not None else ZERO
        loyalty_discounts += discount if discount is not None else ZERO
        sales_count += 1

    expenses_query = models.Expense.query
    if date_from is not None:
        expenses_query = expenses_query.filter(models.Expense.date >= date_from)
    if date_to is not None:
        expenses_query = expenses_query.filter(models.Expense.date <= date_to)
    if branch_id is not None:
        expenses_query = expenses_query.filter(models.Expense.branch_id == branch_id)

    total_expenses = sum(
        (amount for (amount,) in expenses_query.with_entities(models.Expense.amount).yield_per(2000)),
        ZERO,
    )
    actual_paid_sales = gross_sales - loyalty_discounts

    return {
        "gross_sales": gross_sales.quantize(Decimal("0.01")),
        "loyalty_discounts": loyalty_discounts.quantize(Decimal("0.01")),
        "actual_paid_sales": actual_paid_sales.quantize(Decimal("0.01")),
        "sales_count": sales_count,
        "total_expenses": total_expenses.quantize(Decimal("0.01")),
        "operational_difference": (actual_paid_sales - total_expenses).quantize(Decimal("0.01")),
    }


def calculate_daily_sales_revenue(start_date=None, end_date=None, branch_id=None):
    """Return actual paid revenue grouped by day for the selected 30-day window."""
    end_date = end_date or business_today()
    if start_date is None:
        start_date = end_date - timedelta(days=29)
    period_values = calculate_period_sales_revenue(
        "%Y-%m-%d", start_date, end_date, branch_id,
    )
    return _daily_sales_chart(period_values, start_date, end_date)


def _daily_sales_chart(period_values, start_date, end_date):
    labels = []
    values = []
    current = start_date
    while current <= end_date:
        key = current.strftime("%Y-%m-%d")
        labels.append(current.strftime("%d.%m"))
        values.append(float(period_values.get(key, ZERO).quantize(Decimal("0.01"))))
        current += timedelta(days=1)
    return {"labels": labels, "values": values}


def calculate_monthly_sales_revenue(start_date=None, end_date=None, branch_id=None):
    """Return actual paid revenue grouped by month for the selected 12-month window."""
    from app import models

    end_date = end_date or business_today()
    month_index = end_date.year * 12 + end_date.month - 1
    if start_date is None:
        start_month_index = month_index - 11
    else:
        start_month_index = start_date.year * 12 + start_date.month - 1
    start_year, zero_based_month = divmod(start_month_index, 12)
    start_date = start_date or date(start_year, zero_based_month + 1, 1)
    period_values = calculate_period_sales_revenue(
        "%Y-%m", start_date, end_date, branch_id,
    )
    month_names = (
        "январь", "февраль", "март", "апрель", "май", "июнь",
        "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
    )
    labels = []
    values = []
    current_year = start_date.year
    current_month = start_date.month
    while (current_year * 12 + current_month - 1) <= month_index:
        key = f"{current_year:04d}-{current_month:02d}"
        labels.append(f"{month_names[current_month - 1]} {current_year}")
        values.append(float(period_values.get(key, ZERO).quantize(Decimal("0.01"))))
        current_month += 1
        if current_month == 13:
            current_month = 1
            current_year += 1
    return {"labels": labels, "values": values}


def _period_sales_totals(period_format, start_date, end_date):
    from app import db, models

    created_at = models.Sale.created_at
    # SQLite rounds fractional seconds during strftime. Drop them for grouping
    # so the last microsecond stays in the same day as the UTC range filter.
    period = db.func.strftime(
        period_format, db.func.substr(created_at, 1, 19), f"+{BUSINESS_UTC_OFFSET_HOURS} hours",
    ).label("period")
    query = db.session.query(
        period,
        db.func.coalesce(db.func.sum(models.Sale.total_amount), 0),
        db.func.coalesce(db.func.sum(models.Sale.discount), 0),
    ).filter(
        *sale_date_conditions(created_at, start_date, end_date),
    )
    return query, period


def calculate_period_sales_revenue(period_format, start_date, end_date, branch_id=None):
    """Aggregate gross sales less loyalty discounts in SQL, then group by period."""
    from app import models

    query, period = _period_sales_totals(period_format, start_date, end_date)
    if branch_id is not None:
        query = query.filter(models.Sale.branch_id == branch_id)
    result = {}
    for period_key, gross, discount in query.group_by(period).all():
        gross_decimal = Decimal(str(gross))
        discount_decimal = Decimal(str(discount))
        result[period_key] = gross_decimal - discount_decimal
    return result


def calculate_daily_sales_charts_by_branch(branch_ids, start_date, end_date):
    """Return the same daily chart series for each authorized branch in one query."""
    from app import models

    if not branch_ids:
        return {}
    branch_id = models.Sale.branch_id
    query, period = _period_sales_totals("%Y-%m-%d", start_date, end_date)
    rows = query.add_columns(branch_id).filter(branch_id.in_(branch_ids)).group_by(branch_id, period)
    totals = {selected_id: {} for selected_id in branch_ids}
    for key, gross, discount, selected_id in rows:
        totals[selected_id][key] = Decimal(str(gross)) - Decimal(str(discount))
    return {
        selected_id: _daily_sales_chart(period_values, start_date, end_date)
        for selected_id, period_values in totals.items()
    }


def calculate_branch_performance(
    date_from=None,
    date_to=None,
    authorized_branch_ids=None,
    branch_ids=None,
):
    """Calculate grouped actual-paid sales metrics for an explicit branch scope."""
    from app import db, models

    if authorized_branch_ids is not None and branch_ids is not None:
        raise ValueError("Specify only one branch scope argument")

    scope = authorized_branch_ids if authorized_branch_ids is not None else branch_ids
    if scope is None:
        return []

    if isinstance(scope, (str, bytes)):
        scope = [scope]
    else:
        try:
            scope = list(scope)
        except TypeError:
            scope = [scope]

    normalized_scope = []
    for raw_id in scope:
        if isinstance(raw_id, bool):
            raise ValueError("Branch IDs must be integers")
        if isinstance(raw_id, int):
            branch_id = raw_id
        elif isinstance(raw_id, str) and raw_id.strip().isdigit():
            branch_id = int(raw_id.strip())
        else:
            raise ValueError("Branch IDs must be integers")
        if branch_id <= 0:
            raise ValueError("Branch IDs must be positive integers")
        if branch_id not in normalized_scope:
            normalized_scope.append(branch_id)

    if not normalized_scope:
        return []

    sale_conditions = [models.Sale.branch_id == models.Branch.id,
                       *sale_date_conditions(models.Sale.created_at, date_from, date_to)]

    paid_amount = models.Sale.total_amount - db.func.coalesce(models.Sale.discount, 0)
    rows = db.session.query(
        models.Branch.id.label("branch_id"),
        models.Branch.name.label("branch_name"),
        db.func.coalesce(db.func.sum(paid_amount), 0).label("actual_paid_revenue"),
        db.func.count(models.Sale.id).label("sales_count"),
    ).outerjoin(
        models.Sale,
        and_(*sale_conditions),
    ).filter(
        models.Branch.id.in_(normalized_scope)
    ).group_by(
        models.Branch.id,
        models.Branch.name,
    ).order_by(
        models.Branch.name.asc(),
        models.Branch.id.asc(),
    ).all()

    performance = []
    for branch_id, branch_name, actual_paid_revenue, sales_count in rows:
        revenue = Decimal(str(actual_paid_revenue)).quantize(Decimal("0.01"))
        count = int(sales_count)
        average = (revenue / count).quantize(Decimal("0.01")) if count else ZERO
        performance.append({
            "branch_id": branch_id,
            "branch_name": branch_name,
            "actual_paid_revenue": revenue,
            "sales_count": count,
            "average_transaction_value": average,
        })
    return performance


def _report_sale_ids(date_from, date_to, branch_id):
    from app import db, models

    query = db.select(models.Sale.id).where(*sale_date_conditions(models.Sale.created_at, date_from, date_to))
    if branch_id is not None:
        query = query.where(models.Sale.branch_id == branch_id)
    return query


def calculate_top_products(limit=5, branch_id=None, date_from=None, date_to=None):
    """Return products ranked by units sold from completed sales."""
    from app import db, models

    query = db.session.query(
        models.Product.id.label("product_id"),
        models.Product.name.label("product_name"),
        db.func.coalesce(db.func.sum(models.SaleItem.quantity), 0).label("units_sold"),
        db.func.coalesce(
            db.func.sum(models.SaleItem.quantity * models.SaleItem.unit_price),
            0,
        ).label("gross_sales"),
    ).join(
        models.SaleItem, models.SaleItem.product_id == models.Product.id,
    ).filter(
        models.SaleItem.sale_id.in_(_report_sale_ids(date_from, date_to, branch_id)),
    )

    rows = query.group_by(
        models.Product.id,
        models.Product.name,
    ).order_by(
        db.func.sum(models.SaleItem.quantity).desc(),
        models.Product.name.asc(),
    ).limit(limit).all()

    return [
        {
            "product_id": product_id,
            "product_name": product_name,
            "units_sold": int(units_sold),
            "gross_sales": Decimal(str(gross_sales)).quantize(Decimal("0.01")),
        }
        for product_id, product_name, units_sold, gross_sales in rows
    ]


def calculate_category_sales(branch_id=None, date_from=None, date_to=None):
    """Return gross item sales grouped by category without allocating loyalty discounts."""
    from app import db, models

    query = db.session.query(
        db.func.coalesce(models.Category.name, "Без категории").label("category_name"),
        db.func.coalesce(
            db.func.sum(models.SaleItem.quantity * models.SaleItem.unit_price),
            0,
        ).label("gross_sales"),
    ).select_from(models.SaleItem).join(
        models.Product, models.Product.id == models.SaleItem.product_id,
    ).outerjoin(
        models.Category, models.Category.id == models.Product.category_id,
    ).filter(
        models.SaleItem.sale_id.in_(_report_sale_ids(date_from, date_to, branch_id)),
    )

    category_name_expression = db.func.coalesce(models.Category.name, "Без категории")
    rows = query.group_by(category_name_expression).order_by(category_name_expression.asc()).all()
    return [
        {
            "category_name": category_name,
            "gross_sales": Decimal(str(gross_sales)).quantize(Decimal("0.01")),
        }
        for category_name, gross_sales in rows
    ]


def calculate_low_stock(branch_id=None, limit=None):
    """Return branch inventory at or below its configured minimum stock."""
    from app import db, models

    query = db.session.query(
        models.Product.id,
        models.Product.name,
        models.Branch.id,
        models.Branch.name,
        models.BranchInventory.stock_quantity,
        models.BranchInventory.minimum_stock,
    ).join(
        models.BranchInventory, models.BranchInventory.product_id == models.Product.id,
    ).join(
        models.Branch, models.Branch.id == models.BranchInventory.branch_id,
    ).filter(models.BranchInventory.stock_quantity <= models.BranchInventory.minimum_stock)
    if branch_id is not None:
        query = query.filter(models.BranchInventory.branch_id == branch_id)

    query = query.order_by(
        models.Branch.name.asc(),
        models.Product.name.asc(),
        models.Product.id.asc(),
    )
    if limit is not None:
        query = query.limit(limit)

    return [
        {
            "product_id": product_id,
            "product_name": product_name,
            "branch_id": inventory_branch_id,
            "branch_name": branch_name,
            "stock_quantity": stock_quantity,
            "minimum_stock": minimum_stock,
        }
        for product_id, product_name, inventory_branch_id, branch_name, stock_quantity, minimum_stock in query.all()
    ]
