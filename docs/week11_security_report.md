# Week 11.6 — Security and regression report

**Review date:** 2 December 2026, Asia/Bishkek

## Executive summary

The baseline suite passed all 260 tests. After targeted fixes, the full suite passed **268 tests**, including eight new regressions. All six JavaScript files passed syntax checks. SQLite integrity and foreign-key checks passed on temporary copies of the current database and the pre-Week 11 backup. Both sources were opened read-only, and a before-and-after comparison verified that their stored rows remained unchanged.

This review used source inspection, automated tests, synthetic Flask requests, a simulated WhatsApp click handler, and isolated SQLite copies. Browser behavior, live provider calls, and deployed infrastructure were outside the verified results for this run.

## Security mechanisms and verification

| Area | Verified controls |
| --- | --- |
| Staff registration and authentication | Public staff registration rejects account creation. The authorized CLI provisions staff. Login uses Werkzeug password hashes, generic credential errors, bounded inputs, and rate buckets by IP and by IP plus normalized identifier. The password-change form now follows the same maximum length as login. |
| Sessions and roles | Protected requests load the active, persisted staff account and role. Tests verify denial after account deletion, session revocation after password changes and deactivation, continued revocation after reactivation, and role changes on subsequent requests. Admin, Manager, Employee, and customer permissions follow existing policies. |
| Branch isolation and direct access | Employee branch context derives from a valid, active assignment. Tests cover direct receipt, report, Excel, dashboard, expense, POS and related API access. Customer records and loyalty balances follow the existing shared-network policy. Employee-visible purchase history is branch-scoped. |
| CSRF and request limits | The staff guard covers POST, PUT, PATCH and DELETE, including login, logout and POS requests. AI and the customer portal validate their own tokens. Guest claim validation checks a scoped claim token and prepares a cookie. Claim redemption requires customer authentication and portal CSRF. Limits now apply before the token-policy exemptions. Login and portal authentication forms are capped at 16 KiB, other matched write endpoints at 128 KiB, checkout at 100 cart entries, and stock quantities at 1,000,000 units. |
| SQL and HTML handling | Reviewed application queries use SQLAlchemy bound values, model expressions, fixed sort mappings, and fixed literal SQL for transaction control. Flask templates escape ordinary HTML content, embedded chart data uses `tojson`, and AI output uses DOM text nodes and HTTP(S) source links. A fixture verified stored markup is escaped and a quoted search value is handled as data. This was a targeted review. |
| Excel | Both export layouts store user-controlled branch labels as literal string cells. Tests open the generated workbooks and verify that formula-like branch names stay text, and that numeric cells, totals, periods, and branch scopes remain correct. |
| Notifications and audit | Notification read actions and the bell enforce ownership and role visibility. Read state is independent of active/resolved state. The audit page and filters require the persisted Admin role. Tests verify safe audit values, historical actor snapshots, and transactional rollback. Staff authentication failures and access denials use structured security logs that omit submitted credentials and request bodies. |
| Production configuration | Production requires `BMS_SECRET_KEY` from the environment, checks strength and development placeholders, and requires a valid HTTPS `BMS_PUBLIC_BASE_URL`. The production cookie configuration requires Secure and uses HttpOnly and SameSite=Lax. Tests exercise configuration validation. |

## Confirmed issues fixed

| Finding | Correction and regression evidence |
| --- | --- |
| Password changes could accept more characters than staff login accepts. | The profile validates all password fields against the login limit. The regression verifies the original hash stays unchanged. |
| Endpoints with their own token validation skipped the common body cap. | The size limit is enforced separately from CSRF routing. Regressions cover AI, guest validation, and customer login and registration, and verify AI still requires its token. |
| Oversized numeric IDs could reach SQLite, and some digit-like expense values raised a conversion error. | Record IDs are limited to the positive signed 64-bit range. Path IDs outside that range receive 404, and form/filter IDs use their normal validation or fallback path. Regressions verify the invalid writes leave product and expense tables unchanged. |
| Oversized product prices and expense amounts could exceed the stored precision. | Product prices and expense amounts are capped at the existing `Numeric(10, 2)` maximum. Regressions verify out-of-range values create neither business rows nor audit records. |
| Bound database values could appear in exception diagnostics, and a failed product insert logged the submitted SKU directly. | SQLAlchemy hides bind parameters, and the product failure message omits the SKU. Separate regressions prove the markers are absent from the exception and application log. |
| Product deletion failed when dependent inventory rows were present, even without sales or movement history. | The existing authorized deletion removes inventory assignments and resolves active alerts in the same transaction as the product deletion and audit entry. The regression verifies the unread state and notification history are preserved. Existing history guards still apply. |
| A branch could reach deletion with inventory assigned to it from a product based elsewhere. | The branch dependency check includes actual inventory assignments. The regression verifies that the branch and its inventory remain intact. |

## Business regression coverage

| Modules | Evidence |
| --- | --- |
| Dashboard, branches, employees, and users | Automated KPI, branch permission, account provisioning and lifecycle, and audit event tests. Additional fixture smoke check for disposable branch creation, detail and deletion. |
| Products, categories, and multi-branch inventory | Automated creation, editing, stock scoping, movement, threshold, and deletion checks. A separate Flask fixture verified product-category creation, display escaping, editing and deletion. Standard expense-category coverage is in the full suite. |
| POS, sales history, receipts, customer management, and loyalty | Automated successful payment, checkout rollback, concurrent checkout, history isolation, receipts, customer permissions, ledger earning and redemption, and guest claim tests. |
| Customer portal | Automated registration, authentication, per-customer isolation, logout CSRF, guest claims and rollback. |
| Expenses, targets, analytics, and Excel | Automated CRUD, financial totals, target permissions, periods, scope, formula handling, and workbook content checks. |
| WhatsApp report sharing | Automated report link and filtered XLSX checks. A Node simulation verified direct opening, repeat-click suppression, a new tab after the previous one closed, modifier clicks and the blocked-popup path. No change to sharing code. Real Edge/Chrome download and popup behavior and WhatsApp sign-in remain manual checks. |
| AI Business Assistant | Mocked provider tests cover role and branch scope, conversation isolation, research routing, fallback and safe source handling. Live Gemini and Tavily availability, browser rendering, and quotas were untested in this run. |
| Notifications and Audit Log | Automated lifecycle, ownership, recipients, pagination, permission filters, historical actors, rollback and migration checks. |

## Results and database integrity

| Check | Result |
| --- | --- |
| Full suite, baseline | 260 passed |
| Full suite, final | 268 passed |
| `node --check` | Six project JavaScript files passed |
| `git diff --check` | Passed. Git reported existing line-ending conversion warnings in two AI files. |
| Week 11 migrations | Ran staff session versions, notification lifecycle, and audit metadata migrations twice on each temporary copy. The current copy required no changes. The older copy received the expected columns and session versions. The second run made no changes on either copy. |
| SQLite and row preservation | Both copies returned `ok` from `PRAGMA integrity_check` and zero rows from `PRAGMA foreign_key_check`. Additional checks found zero active notification branch orphans and zero missing audit actors in the checked snapshots. All values in the original columns across 18 tables were preserved on each copy. |
| Transaction consistency | Automated failure cases verified rollback for checkout, inventory and its alerts, first-time target updates, audit inserts, and guest claim redemption. |

No Week 11.6 migration is required. This review ran migrations only against temporary copies. The input files were used as read-only sources.

## Remaining risks

| Severity | Risk and scope |
| --- | --- |
| Medium | Login rate limits are in memory and per process. Restarting the app clears them, and multiple workers do not share counts. Specifically, the identifier bucket is tied to IP, so it provides limited defense against distributed guesses. |
| Medium | SQLite foreign-key enforcement is not globally enabled by the app. The current snapshot has zero detected violations. Direct writes can bypass application guards and audit records. Enabling enforcement needs a separate compatibility test, including the legacy audit actor foreign key. |
| Medium | The audit table provides application-level history. A process or operator with direct write access to the SQLite file can alter that history. CLI provisioning without an actor ID is attributed to the local console. |
| Medium | When configured, Gemini can process authorized BMS aggregates and conversation context. Tavily privacy and relevance checks were exercised with mocked providers. Live provider behavior, retention settings, and production access policies were not reviewed. |
| Low | Staff logout clears the current browser cookie. Immediate revocation of other copies of the cookie is tied to password changes and deactivation. |
| Low | TLS termination, proxy and host settings, browser security headers, third-party chart delivery, and dependency advisories were outside this local validation. No external vulnerability scanner or live browser run was performed. |

## Production deployment recommendations

1. Generate a high-entropy `BMS_SECRET_KEY` and inject it through the deployment environment or secret store. Keep it stable across workers. Treat rotation as an event that invalidates existing signed sessions. Set `BMS_ENV=production` and a reachable HTTPS `BMS_PUBLIC_BASE_URL`. Verify Secure, HttpOnly and SameSite on the real HTTPS response.
2. Serve the application behind a production WSGI server and TLS proxy. Restrict accepted hosts, validate proxy forwarding, and apply shared rate limiting for authentication routes before expanding to multiple workers.
3. Limit SQLite, backup and log access to operationally required accounts. Take consistent SQLite backups, rehearse restore and the three Week 11 migrations on copies, and monitor `foreign_key_check`. Store security logs in a restricted destination with retention and access controls.
4. Review dependency advisories and Chart.js delivery before internet-facing deployment. Stage browser security headers with the existing scripts and external assets before enforcing them. Review whether authorized business data may be sent to configured AI providers and keep their credentials outside source control.

## Manual browser verification checklist

- [ ] On HTTPS staging, check production cookie flags. With two staff sessions, change the password in one and confirm the other is rejected. Repeat with an account deactivation and reactivation.
- [ ] Use Admin, Manager and Employee accounts. Confirm sidebar access and direct URL behavior for **Журнал действий**. As an Employee, confirm branch filters cannot expand access to receipts, expenses, analytics, or Excel exports.
- [ ] On staging fixtures, create a product and inventory assignment, complete a sale and confirm the receipt and stock updates. Check relevant expense and sales-target changes in the audit journal.
- [ ] Trigger low stock, mark the alert read, restock above threshold and repeat the drop. Confirm the lifecycle labels, unread count and pagination reflect each action.
- [ ] Register and sign in to the customer portal, redeem a test claim once, and confirm the customer and staff sessions retain their intended scope.
- [ ] In Edge and Chrome, choose a branch and reporting period, download and open the workbook, and check the filters and cell types. Verify that a WhatsApp click opens the service directly, repeated clicks do not trigger duplicate downloads, and the UI instructs manual attachment.
- [ ] If providers are configured, use a non-sensitive question for Gemini and Tavily. Confirm follow-ups, source links, and research-unavailable messaging. Check the audit and security logs for expected events and absence of submitted secrets.
