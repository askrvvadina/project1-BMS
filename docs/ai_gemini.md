# AI Business Assistant Setup

Open **Бизнес-ассистент** from the BMS sidebar as an Admin or Manager. BMS routes the question locally before loading business aggregates.

| Request | Data provided to Gemini alongside the question |
| --- | --- |
| General business advice | Relevant follow-up turns without BMS metrics |
| Internal BMS analysis | Relevant sections of the authorized BMS summary and compatible follow-up turns |
| External market research | Public evidence when available and compatible market follow-up turns |
| Hybrid analysis | Relevant authorized BMS summary sections, compatible follow-up turns, and public evidence when available |

Ambiguous requests default to a response without internal figures. To request those figures, name a BMS metric or explicitly ask for analysis using BMS data. General and market-only requests skip the aggregate lookup. An internal or hybrid request builds the existing authorized summary and selects sections for the Gemini payload. Earlier turns that used BMS metrics are excluded from general and market-only prompts.

Use **Новый чат** to start a separate conversation and **История чатов** to reopen, rename or delete a saved chat. The list groups conversations by their latest activity in Bishkek. SQLite keeps completed question and answer pairs across sign-out and process restarts. A retry with the same request ID yields one saved turn. Simultaneous retries can still make an extra provider call. Deleting a conversation removes its messages. Existing in-memory chats from before phase 15 are unavailable after the upgrade.

Access requires the same staff account, role and branch scope that created the conversation, plus current authorization. A manager reassigned to another branch sees only chats for their current scope. The assistant considers up to four recent turns and sends only compatible excerpts on a follow-up. Internal and hybrid questions load fresh authorized aggregates. Public search evidence can be reused from a short-lived in-process cache. SQLite stores visible messages and citation links as business data. Keep credentials and personal data out of questions and titles. Known credentials and recognizable credential formats are rejected, but arbitrary sensitive text can be hard to distinguish from ordinary questions. Database backups may contain chats deleted after the backup was taken.

The summary contains month-to-date paid sales, daily trends, average checks, target attainment, and recorded expenses by branch and category. The assistant labels the difference **Оплаченная выручка минус зарегистрированные расходы**. Determining profit or loss requires full cost and tax data. The comparison window is the same number of days immediately before the current reporting period. Inventory figures reflect the current stock snapshot and include up to eight low-stock examples. Expense breakdowns include the largest 12 categories across the selected scope and five per branch. Remaining categories are combined into an explicit total.

Admins and unassigned Managers have network scope, matching BMS reporting access. Managers with a persisted branch assignment receive only that branch's metrics. Source records, account details and expense descriptions stay in BMS.

## Obtain a Key

1. Sign in to [Google AI Studio](https://aistudio.google.com/).
2. Create an API key on the [API keys page](https://aistudio.google.com/api-keys).
3. Keep the key server-side. Do not paste it into source files, templates, JavaScript, logs, screenshots, or commits.

## Configure Locally

Install the project's pinned dependencies in the virtual environment.

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

Set the key for the current PowerShell session and run BMS.

```powershell
$env:GEMINI_API_KEY = "your-key-from-google-ai-studio"
.\venv\Scripts\python.exe run.py
```

`GEMINI_MODEL` is optional. The default is `gemini-3.5-flash-lite`. To select another primary model available to your Gemini project, set `$env:GEMINI_MODEL = "your-model-id"` before launching BMS.

`GEMINI_FALLBACK_MODEL` is optional. When it names a different model and the primary returns HTTP 503, BMS makes one fallback attempt with the same minimized payload and the remaining time in the original request budget. Other errors, including HTTP 429 and timeouts, use the standard error handling. The BMS per-user request limit counts the submitted question once.

The server also accepts these optional settings.

| Variable | Default | Purpose |
| --- | ---: | --- |
| `AI_REQUEST_TIMEOUT_SECONDS` | `40` | Gemini request timeout, from 1 to 120 seconds |
| `AI_MAX_QUESTION_CHARS` | `2000` | Maximum question size |
| `AI_MAX_CONTEXT_BYTES` | `32000` | Maximum serialized context size |
| `AI_MAX_OUTPUT_TOKENS` | `4096` | Combined thinking and answer token limit, up to 16384 |
| `AI_REQUEST_LIMIT_PER_USER` | `5` | Per-user requests allowed per rolling window |
| `AI_REQUEST_WINDOW_SECONDS` | `3600` | Per-user rate-limit window in seconds |

The BMS rate limit is enforced per server process and reports the remaining wait. Gemini enforces its own limits per project and model, including Free Tier requests per minute, input tokens per minute and requests per day. [Google AI Studio rate limits](https://aistudio.google.com/rate-limit) · [Gemini quota documentation](https://aistudio.google.com/docs/rate-limits)

## Optional web research

Google Search grounding is supported by the Gemini 3.5 Flash-Lite model on the paid Gemini API tier. The Free Tier can generate text and cannot use that grounding tool through the API. BMS uses the existing Gemini SDK for answers and offers Tavily separately for search. [Gemini model capabilities and pricing](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite#pricing)

Search is disabled by default. Enable Tavily by setting one of these variables before starting BMS.

| Variable | What it enables |
| --- | --- |
| `TAVILY_KEYLESS=1` | Free, rate-limited keyless access for light use. Tavily does not publish a numeric keyless cap. |
| `TAVILY_API_KEY` | Search with a Tavily Researcher (free) API key. It takes precedence when both are configured. |

Use the free Researcher plan with Pay-as-you-go disabled. The plan includes 1,000 credits per month with no credit card required and a documented limit of 100 requests per minute per account or organization. Each basic search uses one credit. [Tavily credits and pricing](https://docs.tavily.com/documentation/api-credits) · [Rate limits](https://docs.tavily.com/documentation/rate-limits) · [Keyless access](https://docs.tavily.com/documentation/keyless)

For example, in PowerShell you can start BMS in keyless mode with these commands.

```powershell
$env:TAVILY_KEYLESS = "1"
.\venv\Scripts\python.exe run.py
```

To use an API key, set `$env:TAVILY_API_KEY = "your-free-tavily-key"` before starting BMS. Remove both variables from the process environment to disable web research.

BMS selects public search topics and locations from predefined terms. Tavily receives the resulting query without raw questions, chat history, BMS figures, branch or employee details, or Gemini credentials. Research outside the predefined topics falls back to advice. Disabled search, provider errors, quota exhaustion, and empty results also fall back to advice with an explicit notice that current information could not be verified.

BMS makes at most one basic search request per eligible question, with a five-second socket timeout and no automatic retry. A follow-up in the same conversation can reuse cached cited evidence for the same topic, region, and search type for up to 30 minutes from retrieval. A request to search again bypasses reuse. Gemini receives bounded, untrusted excerpts that match the public topic. The chat shows the web indicator and links only when the answer cites an accepted source. An undated source can describe a product without establishing that it is a current trend.

For location-specific research, excerpts mentioning the requested public location are ranked first. The assistant treats the mention as a clue and checks what the excerpt actually supports. International data and local product listings cannot establish local demand by themselves.

Enable INFO logging for `app.ai_research` to diagnose skipped searches, HTTP errors, timeouts, invalid responses, and empty or filtered results. Diagnostics contain only outcome categories, HTTP status codes, and result counts.

## Safe Operation and Costs

- The service constructs a client only when analysis is explicitly requested. It makes no startup request and performs no automatic retries (`attempts=1`), including for quota errors.
- Gemini 3.5 Flash-Lite and Gemini 3.8 Flash run with `LOW` thinking. Thinking tokens share the answer budget. If Gemini reports `MAX_TOKENS`, the assistant asks the user to narrow the question and records the finish reason and permitted token counts in the server log. [Gemini thinking limits](https://aistudio.google.com/docs/thinking#token-limits)
- Each question uses its own client. Generation uses the primary model and may use the configured HTTP 503 fallback. The assistant reports configuration, model access, quota, timeout and temporary service failures separately. Server diagnostics include status codes and failure categories without prompts, responses, raw provider errors or keys.
- Keep question text limited to business topics and omit customer or employee personal details and credentials.
- Review billing and data handling for the Gemini project used by BMS. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) · [Gemini terms](https://ai.google.dev/gemini-api/terms)

## Test in BMS

1. Open `http://localhost:5000` and sign in as an Admin or Manager.
2. Select **Бизнес-ассистент**. Send `Проанализируй наши расходы`, then try `Какая доля выручки ушла на аренду?` and `В каких филиалах есть товары ниже минимума?`. Compare the figures against the BMS reports and verify that new questions still work after an error.
3. Ask `Как привлечь клиентов в магазин с небольшим бюджетом?` followed by `Приведи пример.` to check general advice and continuity.
4. Ask `Какие аксессуары для телефона сейчас в тренде?` with search disabled and after enabling Tavily. Check the notice or the linked sources below the answer.
5. Sign in as an Employee and confirm the sidebar link is hidden and direct access to `/ai-assistant` is denied.
6. As an Admin or Manager, ask `Сравни наши остатки с тем, какие аксессуары для телефона сейчас в тренде.` Check whether the answer distinguishes authorized stock figures from public evidence.

## Keep Secrets Out of Git

Use PowerShell session variables or a deployment secret manager. BMS reads the process environment. Revoke and replace any exposed key in Google AI Studio.
