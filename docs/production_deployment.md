# Production deployment

## System requirements

- Windows with 64-bit Python 3.13, tested with Python 3.13.1 and SQLite 3.45.3.
- A single BMS host with a local disk, a dedicated service account, and enough free space for the database, indexes, a backup, and a restore copy.
- One Waitress 3.0.2 process with four request threads. A reverse proxy on the same host terminates HTTPS. [Waitress usage](https://docs.pylonsproject.org/projects/waitress/en/stable/usage.html)

## Install

In PowerShell, from the repository root:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

Create the data and backup directories outside the source tree. Give the service account read and write access to the data directory, including SQLite's journal files. Restrict access to database copies to authorized operators.

## Environment configuration

| Variable | Production value |
| --- | --- |
| `BMS_ENV` | Set to `production`. The `wsgi:app` entry point enforces production mode and turns debug off. |
| `BMS_DATABASE_URI` | Required by `wsgi:app`. Use an absolute path to the initialized database, for example `sqlite:///C:/BMS-data/bms.sqlite`. |
| `BMS_SECRET_KEY` | Required. Generate an independent random value with at least 32 bytes of entropy, for example with Python's `secrets.token_urlsafe(48)`. Inject it from protected service configuration. Keep it stable across restarts and treat rotation as signing users out. |
| `BMS_PUBLIC_BASE_URL` | Required. Use the public HTTPS origin with the actual hostname and optional port. The same origin is used for guest QR links and the hostname is allowlisted in Flask. |
| `BMS_SESSION_COOKIE_SECURE` | Optional. Production defaults to Secure and rejects a false setting. Staff session cookies also use HttpOnly and SameSite=Lax. |
| `BMS_LOYALTY_CLAIM_TTL_DAYS` | Optional positive integer, default `7`. |
| `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL` | Optional AI configuration. Set the key only when enabling Gemini. |
| `TAVILY_API_KEY`, `TAVILY_KEYLESS` | Optional public market search configuration. |
| `AI_REQUEST_LIMIT_PER_USER`, `AI_REQUEST_WINDOW_SECONDS`, `AI_REQUEST_TIMEOUT_SECONDS`, `AI_MAX_QUESTION_CHARS`, `AI_MAX_CONTEXT_BYTES`, `AI_MAX_OUTPUT_TOKENS` | Optional AI tuning. Use the documented defaults until tested with your workload. |

Set production variables in the environment of the service and the maintenance shell. Keep credentials out of source control, command-line arguments, shell history, and logs. Keep `FLASK_DEBUG` unset for production. [Flask configuration](https://flask.palletsprojects.com/en/stable/config/) · [AI configuration](ai_gemini.md)

## Fresh database and first Admin

Set the environment above and use a **new** path. The initialization command creates the current schema, including the report indexes, SQLite triggers, and persistent AI chat tables. Fresh databases start at phase 15.

```powershell
$dbPath = 'C:\BMS-data\bms.sqlite'
$env:BMS_DATABASE_URI = 'sqlite:///C:/BMS-data/bms.sqlite'
.\.venv\Scripts\python.exe -m scripts.database_admin init $dbPath
.\.venv\Scripts\python.exe -m flask --app wsgi:app create-admin
.\.venv\Scripts\python.exe -m scripts.database_admin verify $dbPath
```

Run Admin provisioning from a restricted interactive console. The command prompts for username, email and a hidden password twice. Use a unique strong password. The command records a console provisioning audit event. For later staff provisioning, use an authorized Admin's ID with the existing `--actor-id` option.

## Existing database upgrade

Stop Waitress and other database writers. Create and verify a backup, then rehearse the upgrade on a restored copy. Identify the last successfully applied phase from deployment records and the schema. The command uses that phase and executes each remaining migration in order. A failed multi-phase run can leave earlier phases committed. Restore the pre-upgrade backup to a new path or establish the last completed phase before resuming.

```powershell
$backupPath = 'C:\BMS-backups\bms-before-phase15.sqlite'
.\.venv\Scripts\python.exe -m scripts.database_admin backup $dbPath $backupPath
.\.venv\Scripts\python.exe -m scripts.database_admin upgrade $dbPath --from-phase 14
.\.venv\Scripts\python.exe -m scripts.database_admin verify $dbPath
```

Use the last applied phase in place of `14` for older databases. Phase `0` is the original pre-migration schema. Migration files under `migrations/` run in this order.

| Phase | Migration |
| ---: | --- |
| 1 | `phase1_branch_inventory.py` |
| 2 | `phase2_pos_schema.py` |
| 3 | `phase3_customer_phone_unique.py` |
| 4 | `phase4_loyalty_ledger.py` |
| 5 | `phase5_guest_loyalty_claims.py` |
| 6 | `phase6_customer_portal.py` |
| 7 | `phase7_loyalty_redemption.py` |
| 8 | `phase8_expense_management.py` |
| 9 | `phase9_branch_sales_targets.py` |
| 10 | `phase10_staff_session_version.py` |
| 11 | `phase11_notification_lifecycle.py` |
| 12 | `phase12_audit_log.py` |
| 13 | `phase13_checkout_and_portal_identity.py` |
| 14 | `phase14_performance_indexes.py` |
| 15 | `phase15_ai_chat_history.py` |

Phase 14 is additive and idempotent. It creates six indexes and updates query planner statistics for the affected tables. Migrations run offline and require write access and space for SQLite journals and any historical migration backups.

Phase 15 is additive and idempotent. It creates the AI conversation and message tables. Existing rows and stored UTC timestamps require no conversion. Store backups under restricted access because they now include saved chat messages.

`verify` runs `PRAGMA integrity_check` and `PRAGMA foreign_key_check`. The latter checks relationships declared in the schema, even when runtime enforcement is off. The tested application connection inherited SQLite's default of off. Earlier migrations that enable enforcement do so on their own connections. Since legacy data can include orphaned references and delete behavior depends on the schema, Week 12.5 preserves the runtime setting. Investigate any reported inconsistencies before an upgrade. [SQLite PRAGMA documentation](https://www.sqlite.org/pragma.html#pragma_foreign_key_check)

## Start the server

For local development, use a separate database and development environment with production URL and cookie overrides cleared. Run `python run.py` from the activated virtual environment, or run `.\.venv\Scripts\python.exe run.py`. This is Flask's development server.

For production, run Waitress using the service account:

```powershell
.\.venv\Scripts\waitress-serve.exe --listen=127.0.0.1:8080 --threads=4 `
  --trusted-proxy=127.0.0.1 --trusted-proxy-count=1 `
  --trusted-proxy-headers="x-forwarded-for x-forwarded-proto" `
  --clear-untrusted-proxy-headers wsgi:app
```

Configure one same-host TLS reverse proxy to forward to `127.0.0.1:8080`. Keep the backend port private. The proxy must accept only the configured hostname, preserve the validated public `Host`, overwrite `X-Forwarded-For` with the client address and `X-Forwarded-Proto` with the original scheme, and remove incoming forwarding headers it does not set. Redirect public HTTP to HTTPS. Correct forwarding is required for secure cookie behavior, URL and origin checks, and IP-based rate limits. [Waitress reverse proxy configuration](https://docs.pylonsproject.org/projects/waitress/en/stable/reverse-proxy.html) · [Waitress arguments](https://docs.pylonsproject.org/projects/waitress/en/stable/arguments.html)

## Backup and restore

Use the SQLite Backup API via the maintenance command. It captures a consistent snapshot, including committed data in the WAL if the source uses WAL. Schedule backups during low activity and quiesce writes for the final pre-upgrade snapshot. Use a new destination file each time and protect backup copies as production data. [SQLite Backup API](https://www.sqlite.org/backup.html)

```powershell
.\.venv\Scripts\python.exe -m scripts.database_admin backup $dbPath 'C:\BMS-backups\bms-snapshot.sqlite'
.\.venv\Scripts\python.exe -m scripts.database_admin restore 'C:\BMS-backups\bms-snapshot.sqlite' 'C:\BMS-data\bms-restored.sqlite'
.\.venv\Scripts\python.exe -m scripts.database_admin verify 'C:\BMS-data\bms-restored.sqlite'
```

During recovery, stop writers, restore to a new file, verify it, point `BMS_DATABASE_URI` at the restored file, and restart Waitress. Keep the previous database and its sidecars together for rollback. Test restoring a backup regularly and record how much data and time would be lost at your chosen backup frequency.

## Supported limitations

- One Waitress process per database. Threads share the in-process staff, customer, guest-claim, and AI request-limit state, as well as the public search evidence cache. Restarting clears those in-memory structures. AI conversations survive restarts in SQLite. Multi-worker operation is unverified.
- SQLite serializes writers. Keep the database on local disk and measure lock errors, concurrent checkout, and report latency before raising load. The configuration does not change journal mode or global foreign-key enforcement. [SQLite concurrency](https://www.sqlite.org/lockingv3.html) · [SQLite WAL](https://www.sqlite.org/wal.html)
- External AI calls and report generation occupy a request thread. Size proxy timeouts for the supported operations and monitor busy threads, database lock errors, disk, and backup success.

## Smoke-test checklist

Week 12.5 verification used a clean Windows virtual environment and disposable databases. It covered fresh initialization and Admin provisioning, a populated legacy upgrade through phases 1–14, backup and restore including committed WAL data, and Waitress with four threads on the restored database. Local HTTP requests supplied the headers expected from the TLS proxy. Public TLS and an installed reverse proxy still require the following staging checks.

- Run the initialization or upgrade and `verify` against a staging copy. Restore and verify a backup before switching the live database path.
- Start the documented Waitress command. From the public HTTPS origin, verify the configured host works, an unexpected host is rejected, and responses contain no debug traceback.
- Sign in as Admin. Inspect Secure, HttpOnly and SameSite=Lax on the session cookie and verify dashboard, analytics, Excel download, notifications and Audit Log.
- In isolated staging data, confirm Manager and employee branch access, employee checkout and receipt, repeat submission idempotency, and customer portal loyalty history. Scan a staged guest receipt QR to check the public HTTPS origin.
- If providers are configured, use synthetic questions to check general and market requests, internal authorization and follow-ups. Confirm proxy forwarding and rate-limit behavior without printing keys, prompts or customer data.
- In staging, check dashboard activity and low-stock links under staff roles, audit dates around midnight Bishkek time, and AI chat restoration after sign-out and restart. Check rename, deletion and mobile history navigation with synthetic conversation text.

The optional Chrome regression runs with `python -m unittest discover -s tests -p ai_browser_smoke.py`. It uses disposable data and a mocked Gemini response. Set `BMS_TEST_CHROME` to a Chrome executable if it is installed outside the default Windows location.
