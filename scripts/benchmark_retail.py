"""Benchmark BMS against deterministic, disposable SQLite retail datasets."""

import argparse
import hashlib
import json
import platform
import random
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import event
from werkzeug.datastructures import MultiDict

from app import create_app, db, models
from app.ai_context import build_ai_context
from app.reporting_dates import utc_midnight
from app.sales_targets import calculate_branch_target_progress


TODAY = date(2026, 12, 13)
START = TODAY - timedelta(days=364)
MONTH_START = TODAY.replace(day=1)
BRANCH_IDS = list(range(1, 11))


def seed(sale_count):
    rng = random.Random(1205)
    with db.engine.begin() as connection:
        def insert(model, rows):
            connection.execute(model.__table__.insert(), rows)

        insert(models.Branch, [{"id": i, "name": f"Branch {i:02}", "address": "Synthetic"} for i in BRANCH_IDS])
        insert(models.Employee, [
            {"id": i, "branch_id": (i - 1) // 10 + 1, "full_name": f"Employee {i:03}",
             "position": "Sales", "hire_date": START, "status": "active"} for i in range(1, 101)
        ])
        insert(models.User, [
            {"id": i, "username": f"staff{i}", "email": f"staff{i}@example.invalid",
             "password_hash": "benchmark-disabled", "role": "admin" if i == 1 else "employee",
             "employee_id": i, "session_version": f"{i:032x}"} for i in range(1, 101)
        ])
        insert(models.Category, [{"id": i, "name": f"Category {i:02}"} for i in range(1, 21)])
        insert(models.Product, [
            {"id": i, "name": f"Product {i:04}", "sku": f"SKU-{i:04}", "category_id": i % 20 + 1,
             "branch_id": (i - 1) // 100 + 1, "purchase_price": Decimal("55.34"),
             "selling_price": Decimal("125.67"), "stock_quantity": 0, "minimum_stock": 0}
            for i in range(1, 1001)
        ])
        inventory = {
            (branch, product): (branch - 1) * 200 + offset
            for branch in BRANCH_IDS
            for offset, product in enumerate(
                (((branch - 1) * 100 + step) % 1000 + 1 for step in range(200)), 1,
            )
        }
        insert(models.BranchInventory, [
            {"id": inventory_id, "branch_id": branch, "product_id": product,
             "stock_quantity": inventory_id % 180, "minimum_stock": 8}
            for (branch, product), inventory_id in inventory.items()
        ])
        insert(models.Customer, [
            {"id": i, "name": f"Customer {i:04}", "phone": f"+996555{i:06}",
             "email": f"customer{i:04}@example.invalid", "registration_date": START,
             "portal_session_version": f"{i:032x}"} for i in range(1, 5001)
        ])
        insert(models.BranchSalesTarget, [
            {"branch_id": branch, "daily_target": Decimal("12345.67"),
             "monthly_target": Decimal("370370.10")} for branch in BRANCH_IDS
        ])
        insert(models.ExpenseCategory, [{"id": i, "name": f"Expense {i}"} for i in range(1, 7)])
        insert(models.Expense, [
            {"branch_id": (i - 1) % 10 + 1, "category_id": i % 6 + 1, "category": f"Expense {i % 6 + 1}",
             "amount": Decimal(10300 + i % 95234) / 100, "description": "Synthetic expense",
             "date": START + timedelta(days=i % 365)} for i in range(1, sale_count // 20 + 1)
        ])
        for first in range(1, sale_count + 1, 1000):
            sales, items, movements, loyalty = [], [], [], []
            for sale_id in range(first, min(first + 1000, sale_count + 1)):
                branch = rng.choice(BRANCH_IDS)
                local_date = START + timedelta(days=rng.randrange(365))
                created = utc_midnight(local_date) + timedelta(seconds=rng.randrange(86400))
                customer_id = rng.randint(1, 5000) if sale_id % 4 != 0 else None
                products = [((branch - 1) * 100 + offset) % 1000 + 1
                            for offset in rng.sample(range(200), 2)]
                total = Decimal("0.00")
                for product in products:
                    price = Decimal(rng.randrange(10000, 199900)) / 100
                    quantity = rng.randint(1, 3)
                    total += price * quantity
                    items.append({"sale_id": sale_id, "product_id": product, "quantity": quantity,
                                  "unit_price": price})
                    if sale_id % 5 == 0:
                        movements.append({"sale_id": sale_id, "product_id": product,
                                          "branch_inventory_id": inventory[branch, product],
                                          "transaction_type": "sale_out", "quantity": -quantity,
                                          "created_at": created})
                discount = Decimal("2.00") if customer_id and sale_id % 3 == 0 else None
                sales.append({"id": sale_id, "branch_id": branch, "customer_id": customer_id,
                              "total_amount": total, "discount": discount, "created_at": created,
                              "payment_method": rng.choice(("cash", "card")),
                              "created_by_user_id": (branch - 1) * 10 + 1})
                if customer_id:
                    loyalty.append({"sale_id": sale_id, "customer_id": customer_id, "branch_id": branch,
                                    "transaction_type": "earn", "points": int((total - (discount or 0)) / 100),
                                    "operation_id": f"benchmark-earn-{sale_id}", "created_at": created})
            insert(models.Sale, sales)
            insert(models.SaleItem, items)
            insert(models.InventoryTransaction, movements)
            insert(models.LoyaltyTransaction, loyalty)
        connection.exec_driver_sql("ANALYZE")


def measure(engine, operation, repeats):
    queries = []
    elapsed = []

    def capture(conn, cursor, statement, params, context, executemany):
        queries.append((statement, params))

    operation()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        for _ in range(repeats):
            queries.clear()
            start = perf_counter()
            value = operation()
            elapsed.append((perf_counter() - start) * 1000)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    plans = []
    with engine.connect() as connection:
        for statement, params in dict.fromkeys(queries):
            if statement.lstrip().upper().startswith("SELECT"):
                plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
                plans.append({"sql": " ".join(statement.split()), "plan": [row[3] for row in plan]})

    return {
        "median_ms": round(median(elapsed), 2), "samples_ms": [round(t, 2) for t in elapsed],
        "queries": len(queries), "fingerprint": hashlib.sha256(value).hexdigest(), "plans": plans,
    }


def benchmark(database, sale_count, repeats):
    app = create_app({
        "TESTING": True, "ENVIRONMENT": "development", "SECRET_KEY": "isolated-benchmark",
        "PUBLIC_BASE_URL": None, "SESSION_COOKIE_SECURE": False,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database.as_posix()}",
    })
    with app.app_context():
        db.create_all()
        seed(sale_count)
        engine = db.engine
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username="staff1", role="admin", staff_session_version=f"{1:032x}",
                       staff_csrf_token="benchmark-csrf")

    def request(path, query=()):
        response = client.get(path, query_string=MultiDict(query))
        if response.status_code != 200:
            raise RuntimeError(f"{path} returned {response.status_code}")
        if response.mimetype.endswith("spreadsheetml.sheet"):
            if not response.data.startswith(b"PK"):
                raise RuntimeError("Report did not return an XLSX workbook")
            # ZIP and document metadata timestamps vary between runs.
            return b"xlsx"
        return response.data

    def internal(function):
        with app.app_context():
            return json.dumps(function(), default=str, sort_keys=True).encode()

    filters = [("start_date", START.isoformat()), ("end_date", TODAY.isoformat())]
    operations = {
        "dashboard": lambda: request("/", filters),
        "dashboard_branch": lambda: request("/", [("branch_id", "3"), *filters]),
        "pos_catalog_and_customers": lambda: request("/sales", [("branch_id", "3")]),
        "customer_lookup": lambda: request("/customers", [("q", "0471")]),
        "sales_history": lambda: request("/sales/history", [("branch_id", "all")]),
        "sales_history_filtered": lambda: request("/sales/history", [
            ("branch_id", "3"), ("payment_method", "card"), ("date_from", MONTH_START.isoformat()),
            ("date_to", TODAY.isoformat()),
        ]),
        "branch_analytics": lambda: request("/branch-analytics", filters),
        "sales_targets": lambda: internal(lambda: calculate_branch_target_progress(BRANCH_IDS, TODAY)),
        "excel_report": lambda: request("/branch-reports", [
            ("branch_id", "all"), ("month", "2026-12"), ("download", "excel"),
        ]),
        "ai_context": lambda: internal(lambda: build_ai_context(db.session.get(models.User, 1), MONTH_START, TODAY)),
    }
    try:
        with engine.connect() as connection:
            counts = {
                table: connection.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one()
                for table in ("branches", "employees", "products", "customers", "sales", "sale_items",
                              "branch_inventory", "inventory_transactions", "expenses", "loyalty_transactions")
            }
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise RuntimeError("Benchmark seed contains invalid references")
        with patch("app.business_today", return_value=TODAY), patch("app.ai_context.business_today", return_value=TODAY):
            return {"rows": counts, "operations": {name: measure(engine, op, repeats) for name, op in operations.items()}}
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[10000, 100000])
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if args.repeats < 1 or any(size < 100 for size in args.sizes):
        parser.error("Use at least one repetition and at least 100 sales per dataset")
    with TemporaryDirectory(prefix="bms-benchmark-") as temporary:
        results = {
            "environment": {"os": platform.platform(), "python": platform.python_version(),
                            "sqlite": sqlite3.sqlite_version, "processor": platform.processor()},
            "business_date": TODAY.isoformat(), "repeats": args.repeats,
            "datasets": {size: benchmark(Path(temporary) / f"retail-{index}.sqlite", size, args.repeats)
                         for index, size in enumerate(args.sizes)},
        }
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
