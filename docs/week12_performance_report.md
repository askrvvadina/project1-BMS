# Week 12.5 performance report

## Environment and method

Measured on Windows 11 build 26300, Intel64 family 6 model 186, CPython 3.13.1, and SQLite 3.45.3. The benchmark used fresh local-disk SQLite files, a fixed synthetic seed, SQLite `ANALYZE` on both versions, and a fixed Bishkek business date of 13 December 2026. Each operation ran once to warm up, followed by seven sequential timed runs. Tables show median wall time and executed SQL statements per operation. The HTTP cases include Flask routing, authorization, and template rendering or XLSX generation via the local test client. Service cases call the same calculation functions as the application. The measurements exclude network transport, browser rendering, and external AI providers.

Both datasets contain 10 branches, 100 employees and staff accounts, 1,000 products, 5,000 customers, and 2,000 branch inventory positions. Sales span 365 business days with varied payment methods, customer-linked and guest sales, discounts, and two line items per sale. Timestamps are randomized relative to sale IDs, which also exercises dates that arrive out of order. Loyalty entries are synthetic earn transactions.

| Rows | Smaller dataset | Larger dataset |
| --- | ---: | ---: |
| Sales | 10,000 | 100,000 |
| Sale items | 20,000 | 200,000 |
| Inventory movements | 4,000 | 40,000 |
| Expenses | 500 | 5,000 |
| Loyalty transactions | 7,500 | 75,000 |

Reproduce a run from the repository root with the virtual environment active. The command creates and removes its own temporary databases and writes JSON with all seven timings and the SQLite plan for each distinct captured SELECT. To compare versions, copy the same benchmark script to a disposable Week 12.4 checkout and run it against both checkouts with the same environment and arguments.

```powershell
python -m scripts.benchmark_retail --sizes 10000 100000 --repeats 7
```

## Before and after

Dashboard and branch analytics use a 365-day filter. Branch-specific dashboard and POS use branch 3. The filtered history uses branch 3, card payments, and December through the reporting day. The separate customer directory test searches across name, phone, and email for a substring. Target progress, Excel branch comparison, and AI context use the current reporting month.

| Operation | 10k before → after, ms | 100k before → after, ms | SQL statements before → after |
| --- | ---: | ---: | ---: |
| Network dashboard | 75.74 → 64.10 | 792.68 → 707.72 | 14 → 13 |
| Branch dashboard | 23.56 → 14.78 | 168.79 → 81.44 | 14 → 13 |
| POS catalog and customer options | 40.29 → 16.19 | 38.34 → 16.58 | 8 → 6 |
| Customer directory lookup | 8.91 → 8.32 | 8.99 → 8.79 | 4 → 4 |
| Network sales history | 9.34 → 3.41 | 61.42 → 10.21 | 6 → 6 |
| Filtered sales history | 5.09 → 3.46 | 17.94 → 3.85 | 8 → 6 |
| Branch analytics page | 33.13 → 9.38 | 323.34 → 29.56 | 19 → 10 |
| Sales target progress | 23.89 → 4.75 | 253.54 → 7.05 | 14 → 5 |
| Excel branch comparison | 12.53 → 8.00 | 79.76 → 8.96 | 5 → 5 |
| AI business context | 21.49 → 7.85 | 277.19 → 22.09 | 16 → 14 |

Synthetic HTML and serialized service outputs matched by SHA-256 in both datasets, including financial totals, chart values, and the authorized AI context. Excel timings include the workbook build and response. The benchmark checks the XLSX signature, and the automated export tests check workbook contents.

## Query plans and changes

| Workload | Before | After |
| --- | --- | --- |
| Network history page | `SCAN sales` and a temporary ordering B-tree | `SCAN sales USING INDEX ix_sales_created_at` in page order |
| Branch, date and payment history | `SCAN sales` and a temporary ordering B-tree. The count joined seller and customer. | `SEARCH sales USING INDEX ix_sales_branch_created_at (branch_id=? AND created_at>? AND created_at<?)`. Seller and customer joins run for the page only. |
| Dashboard finance and trend reads | `SCAN sales` and `SCAN expenses` | Covering date or branch/date sales index. Expense date and branch/date queries use `ix_expenses_date` and `ix_expenses_branch_date`. |
| Dashboard top products and categories | `SCAN sale_items` and then a primary-key sales lookup | Date-filtered sale IDs from a covering index and `SEARCH sale_items USING INDEX ix_sale_items_sale_id (sale_id=?)`. Grouping and ranking still use temporary B-trees. |
| Branch analytics, target progress, Excel, and AI branch metrics | `SCAN sales LEFT-JOIN` for branch totals. The target chart repeated a sales scan per branch. | `SEARCH sales USING COVERING INDEX ix_sales_branch_created_at (...) LEFT-JOIN`. Target charts use one daily aggregation grouped by branch and date. AI context reuses its loaded branch actuals and targets. |
| POS customer options | `SCAN customers` and a name sort. The query loaded complete records. | `SCAN customers USING COVERING INDEX ix_customers_name`. The query reads customer ID and name, and POS and history reuse the already loaded branch list. |
| Customer substring lookup | Full scan for the name, phone, or email contains match | The count still scans. Search semantics and pagination are retained. |

The first index version used date and branch/date access without covering the monetary columns. The 100k network dashboard regressed from 792.68 to 2,241.86 ms. The resulting query plans selected timestamp-ordered sales and item lookups, causing many table reads for a wide period. The final indexes cover the existing date/order keys and money columns. The dashboard filters sale IDs before reading their items. It also counts sales while scanning the same Decimal values for gross and discount totals. Monetary formulas, rounding, and Bishkek date boundaries are retained.

## Scaling limits

These are warm, single-request measurements on synthetic data. They establish neither concurrent checkout throughput nor production latency. The year-wide network dashboard still takes about 708 ms at 100,000 sales. Its large range scans, groupings, and per-row Decimal totals will continue to grow with volume. The POS still renders all customer options, and the directory retains substring matching. The new indexes add database space and write maintenance work. The benchmark did not measure those costs.

For future scaling, profile concurrent checkout and reporting with production-like volume and monitor SQLite lock waits, busy errors, storage, and high-percentile request latency. Use those measurements to decide whether to pursue paged POS lookup, precomputed reporting totals with explicit precision tests, or changes to worker state and SQLite operations. Week 12.5 supports one Waitress process. [Production deployment](production_deployment.md)
