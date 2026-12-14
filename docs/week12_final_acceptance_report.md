# Week 12.6 final acceptance report

- **Project** Retail Business Management System (BMS)
- **Acceptance date** 14 December 2026, Asia/Bishkek
- **Release decision** **CONDITIONAL PASS — ready for the final demonstration**

## Executive summary

The supported retail workflow passed with disposable SQLite data in Chrome and Edge. Staff setup, inventory, paid and guest checkout, loyalty, expenses, sales targets, reporting, notifications, audit, and the AI assistant were verified through their dependent modules. A clean Windows installation and local production startup also passed. The working database was outside all runs.

The conditions apply to public production rollout. Public TLS and the installed proxy still need a staging check, backup access controls need confirmation on the deployment host, and sustained concurrent throughput was outside this acceptance run. A demonstration using isolated data and one application process is ready. Existing POS customer activation and employee scheduling remain deferred.

## Completed functionality and end-to-end evidence

| Workflow | Acceptance evidence | Result |
| --- | --- | --- |
| Staff authentication and permissions | Admin, Manager and Employee signed in through browser forms. Flask tests checked direct URLs, JSON requests, role changes, wrong credentials and revoked sessions. | Pass |
| Branches, employees and catalog | Created and edited a branch, created a second branch, created an employee, linked the employee login, and created a category and product in each browser. Regression tests cover validation and deletion guards. | Pass |
| Inventory and notifications | Assigned the product to a second branch, sold the primary branch to zero, replenished and wrote off stock, and checked notification deduplication, resolution and read state. A concurrent threshold/checkout regression verifies reconciliation from committed stock. | Pass |
| POS, receipts and sales history | Completed a customer-linked sale and a guest sale, opened a receipt, used the payment filter, and attempted a branch override under the Employee role. Replaying the captured checkout returned its recorded result. Fault-injection tests verified atomic rollback and concurrent checkout tests verified duplicate and oversell protection. | Pass |
| Customer portal and loyalty | Registered a new customer, signed in, confirmed the guest award, checked loyalty history and balance, and verified the used claim was rejected. Staff and customer sessions remained separate. | Pass |
| Expenses, targets and financial reporting | Recorded an expense and daily target, then compared dashboard, branch analytics, a same-period report, the downloaded XLSX, and authorized AI context. | Pass |
| Audit Log and dashboard activity | Used the Admin Audit Log and filters and verified sale events. Checked the recent activity link, branch-scoped activity, and the filtered low-stock link. A Manager’s direct Audit Log request returned 403. | Pass |
| AI Business Assistant | Real browser smoke checks exercised saved conversations, reload, rename, delete and mobile focus behavior with a mocked model. Flask regressions verified persistence across logout and application restart, scope changes, ownership and payload minimization. Public live requests checked Gemini and Tavily separately from mocked coverage. | Pass |

## Financial and data consistency

The browser fixture used the same East branch and the same Bishkek business day wherever a comparison was made. A West branch held a separate assignment for the same product.

| Metric | Observed value and reconciliation |
| --- | --- |
| Paid revenue and average transaction value | Two sales at **250.25 сом** each. Dashboard, branch report, daily chart data, XLSX and AI context agreed on **500.50 сом** paid. Branch analytics and AI context agreed on **250.25 сом** per transaction. |
| Recorded expenses and operational difference | **30.25 сом** in recorded expenses and **470.25 сом** for paid revenue minus recorded expenses. Dashboard and AI context agreed. |
| Sales targets and XLSX | **1,000.00 сом** daily target, **−499.50 сом** difference, and **50.05%** completion. The workbook stored the percentage as the numeric fraction **0.5005** with percentage formatting. Automated tests also checked month length, future cells, past periods and employee export scope. |
| Inventory and loyalty | East moved from **2 → 0 → 3 → 2** units after the two sales, replenishment and write-off. West held **5** units throughout. The linked sale and the claimed guest sale each earned **2** points. The customer balance was **4**. |
| Audit and notifications | Exactly two store sales, two sale items, and two checkout audit events remained after replay. One active low-stock alert was deduplicated, resolved after replenishment, and marked read. |
| Date boundaries and discounts | An independent cross-month fixture reconciled **275.00 сом** net paid, **20.00 сом** expenses and **255.00 сом** difference. It includes a discount and records immediately around Bishkek midnight. The new regression also covers legacy SQLite rows without fractional seconds. |

The dashboard’s gross product and category charts use a separate metric from paid revenue. Current product categories determine historical category grouping. Historical target reports apply the currently configured daily target, including for past months. Both policies were retained.

## Security verification

- Staff and customer session regressions covered stale identity after ID reuse, password and status changes, and revoked sessions. Employee branch scope held for POS, receipts, analytics and workbook downloads. The Customer portal and AI history had separate authenticated boundaries.
- Direct URL and API tests covered Admin-only actions, employee branch overrides, CSRF on staff and portal writes, private AI conversation operations, malformed IDs, and input size or payment limits. Workbook tests verified that formula-like names are exported as text.
- Checkout replay checks covered equal payloads, conflicting payloads, concurrent duplicates and reassignment while retrying. Injected failures verified rollback of sale, stock, claim and loyalty side effects.
- AI tests checked ownership for list, read, rename, delete and append, including concurrent scope changes. The actual mocked outbound payloads verified bounded conversation history, general and market minimization, authorized internal and hybrid context, and public-only Tavily queries. Known credential patterns are rejected from chat history. Arbitrary sensitive text still requires care from users and operators.
- Git ignore tests covered SQLite files, sidecars, backup variants, `.env`, `.env.local` and `.env.production`. The tracked-path check found no environment or database files in the repository. Backups contain business data and saved chats and require restricted storage and service-account access.

## Browser and responsive design

Chrome 158.0.8127.37 and Edge 159.0.4402.55 each passed **85 page-width checks** across 17 representative pages at **360, 390, 768, 1024, and 1440 px**. The populated dashboard overflow originally reproduced at 360, 390, and 1024 px in both browsers. The single-column dashboard product grid now allows its track to shrink, so wide tables scroll within their panel. The expanded browser smoke catches the original failure. Keyboard checks covered hidden sidebar focus, Escape, and focus restoration for staff navigation and AI chat history.

Browser workflows covered forms, navigation, filters, receipts, workbook downloads, chart rendering, and chat controls. There were no uncaught JavaScript exceptions in the exercised paths. The browser requested the default favicon and received a cosmetic 404. The permission and duplicate-claim probes deliberately produced 403 and 409, respectively.

| Integration | How it was verified | Observed result |
| --- | --- | --- |
| Gemini | Live BMS endpoint with two public Russian questions and an isolated synthetic account | Both returned HTTP 200 and an answer. |
| Tavily | Live public market query through BMS | Five results were accepted by the relevance filter. The answer cited two sources. |
| Chart.js | Live CDN HTTPS fetch and real Chrome and Edge rendering with that downloaded 4.4.7 asset served by the isolated fixture | CDN returned HTTP 200. Dashboard and branch analytics charts rendered in both browsers. Browser-to-CDN transport at the deployment site still needs a staging check. |
| WhatsApp Web | Live landing-page HTTP check and simulated application handoff in both browsers | Landing page returned HTTP 200. The app opened the expected target in the simulation and offered the XLSX for manual attachment. The authenticated attachment step was outside this run. Zero messages were sent. |
| AI chat UI | Chrome and Edge with mocked Gemini and scripted rename/delete dialog decisions | Creation, reload, rename, deletion, and mobile controls passed. Provider errors and HTTP 503 fallback were verified with mocks. |

## Performance benchmark summary

The Week 12.5 warm benchmarks used synthetic datasets with 10 branches, 100 employees, 1,000 products, 5,000 customers, and 10,000 or 100,000 sales. At 100,000 sales, reported medians improved from **792.68 to 707.72 ms** for the network dashboard, **323.34 to 29.56 ms** for branch analytics, **253.54 to 7.05 ms** for sales targets, and **277.19 to 22.09 ms** for AI context generation. These are local single-request results with external AI latency excluded. Covering sales indexes, batched branch trends and leaner POS loading remain in place. They establish no sustained load or multi-worker capacity. [Detailed benchmark and query plans](week12_performance_report.md)

The Week 12.6 rerun used both dataset sizes with seven warm repetitions. The 100,000-sale medians were **696.56 ms** for dashboard (14 SQL statements including recent activity), **29.66 ms** for branch analytics (10), **7.16 ms** for sales targets (5), **9.69 ms** for XLSX export (5), and **21.32 ms** for AI context generation (14). Filtered history still used the branch/date sales index and took **3.88 ms** (6 statements). These figures measure the local synthetic workload.

## Database and deployment readiness

- A clean Windows virtual environment installed the pinned requirements and passed `pip check`. Current initialization created the Phase 15 schema. First Admin provisioning hid the password and recorded the console audit event.
- A populated legacy fixture built from the original schema at Git revision `8b7a232` upgraded in order through Phases 1–15. Sales and starting stock survived. The acceptance suite also tested Phase 15 reruns and backup and restore with committed WAL data.
- SQLite integrity and foreign-key checks passed on fresh, migrated and restored copies. Runtime foreign-key enforcement retains its existing setting. Maintenance commands check the declared relationships explicitly.
- Waitress started `wsgi:app` on loopback with one process and four threads against the restored database. Strong-secret validation rejected a weak key. Debug was off, unexpected hosts returned 400, and the staff session cookie was Secure, HttpOnly and SameSite=Lax. Proxied HTTPS headers were simulated locally. [Production setup and migration order](production_deployment.md)

## Week 12 assessment traceability

The recovered Week 12.1 assessment supplied by the user was based on `11a4c7a` and recorded 0 Critical, 3 High, 9 Medium and 1 Low findings. Each status below reflects current code and acceptance evidence.

| Finding | Severity | Final status | Evidence |
| --- | --- | --- | --- |
| F1 Customer session identity | High | Resolved | Portal sessions use per-account identity. Deletion and SQLite ID reuse tests rejected stale dashboard and claim access. |
| F2 Checkout idempotency | High | Resolved | The unique operation ID, request fingerprint and saved result handled equal and conflicting replays. Real browser replay and concurrent tests confirmed a single set of side effects. |
| F3 Production deployment readiness | High | Resolved for supported topology | Clean install, initialization, Admin provisioning, Phase 1–15 legacy upgrade, restore, and Waitress on Windows passed. Public TLS and proxy deployment remain staging conditions. |
| F4 Monthly dashboard filtering | Medium | Resolved | Tests matched monthly buckets and custom-range totals. Week 12.6 corrected a second boundary case for legacy timestamps and verified shared dashboard, history, report and AI totals. |
| F5 Expense precision | Medium | Resolved | Expense create and edit regressions rejected sub-cent values. Existing legacy data remained intact, and Decimal totals reconciled across modules. |
| F6 Date range validation | Medium | Resolved | Invalid calendar values, reversed ranges, range size, and calendar edges were tested without server errors. Bishkek midnight tests include whole and fractional seconds. |
| F7 Branch product KPI | Medium | Resolved | Dashboard counts come from branch inventory assignments, count zero stock as an assignment, and deduplicate products in the network total. Tests compare against expected catalog scope. |
| F8 Existing customer portal activation | Medium | **Deferred** | Phone-only registration of an existing POS record remains blocked. Activation requires approval of ownership evidence, approver authority and dispute handling. [Activation proposal](customer_activation_proposal.md) |
| F9 AI context minimization | Medium | Resolved | Provider-payload tests confirmed general and market prompts omit internal aggregates, internal and hybrid questions respect branch scope, and Tavily queries use public terms. Persisted history follows the same rules. |
| F10 Database performance | Medium | Resolved for measured workloads | Phase 14 created six additive indexes. Query plans and timed benchmarks verified shorter history, reporting, target and AI-context paths. Concurrent production throughput remains unverified. |
| F11 Mobile sidebar accessibility | Medium | Resolved in tested browsers | Chrome and Edge verified keyboard focus protection, Escape, focus restoration and breakpoint behavior for staff navigation and AI history. The separate populated dashboard overflow was fixed in this stage. |
| F12 Navigation, localization and documentation | Low | Resolved within scope | Shifts is hidden from navigation and displays the deferred status at its permitted direct route. **Скачать Excel** was verified with an actual download. Gemini HTTP 503 fallback is documented and covered by mocked tests. Employee scheduling remains deferred. |
| F13 Git backup protection | Medium | Resolved for documented file patterns | Ignore checks passed for database files, SQLite sidecars and backups. Week 12.6 extended secret-file protection to common `.env.*` variants while allowing `.env.example`. |

The additional assessment risks were reviewed. Bishkek dates were checked across reporting, receipts and audit. Concurrent threshold updates and checkout were covered by the notification regression. AI chats now persist in SQLite, while rate-limit counters and public evidence caching remain process-local. SQLite remains a single-writer design. The historical target and product category policies described above were preserved.

## Final regression results

- `python -m unittest discover -s tests -v` — **299 passed**, including the two new regression cases for legacy sales dates and Git ignore rules.
- `python -m unittest discover -s tests -p ai_browser_smoke.py` — passed separately in Chrome and Edge, including the new populated-dashboard overflow regression. The smoke harness uses a dedicated blank tab for browser startup.
- `node --check` — all **6 JavaScript files** passed. `git diff --check` passed.
- Working database untouched. No commit, push or external deployment.

## Final manual verification checklist

- [ ] Start a disposable demo database or use a verified restored copy. Confirm Phase 15 and successful integrity and foreign-key checks.
- [ ] Sign in as Admin, Manager, Employee and a test Customer. Check each role's navigation, employee branch scope and Customer portal separation.
- [ ] Run a labelled demo sale with one linked customer and one guest. Verify receipt, stock, loyalty, low-stock alert, recent activity and Audit Log. Replay the exact checkout operation and confirm only one sale is recorded.
- [ ] Use identical Bishkek branch/date filters for dashboard, analytics, branch report and XLSX. Confirm gross and paid revenue labels and current target and category policies.
- [ ] On a narrow viewport, use keyboard navigation and Escape in the staff and chat sidebars. Reopen a saved chat and verify a different staff account cannot read it.
- [ ] If showing integrations, use public AI questions. Verify source links and the WhatsApp handoff, with no live message sent.
- [ ] Before public rollout, rehearse backup and restore with the production service account, verify proxy and public HTTPS behavior, inspect backup access controls, and check concurrent checkout and report load under the intended traffic.
