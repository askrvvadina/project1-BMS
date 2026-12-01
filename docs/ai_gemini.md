# AI Business Assistant Setup

Open **AI Бизнес-ассистент** from the BMS sidebar as an Admin or Manager. You can ask questions in Russian about BMS metrics, marketing, pricing, product selection, business development, and market trends. Every valid request sends Gemini a compact, current summary of the user's authorized BMS figures and a bounded excerpt of the recent conversation. Gemini uses figures that help answer the question and can combine those figures with market evidence and practical recommendations.

The visible transcript resets when the page reloads. The server keeps up to four recent turns per signed-in session for follow-ups. History expires after 30 minutes of inactivity, is kept in process memory, and is scoped to the user's current role and branch access. Signing in again starts a new conversation. Restarting the process or switching workers can also clear the available history.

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

`GEMINI_MODEL` is optional. The default is `gemini-3.5-flash-lite`. To select another model available to your Gemini project, set `$env:GEMINI_MODEL = "your-model-id"` before launching BMS. Gemini uses the configured model for every request.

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

BMS makes at most one basic search request per eligible question, with a five-second socket timeout and no automatic retry. A follow-up in the same session can reuse cited evidence for the same topic, region, and search type for up to 30 minutes from retrieval. A request to search again bypasses reuse. Gemini receives bounded, untrusted excerpts that match the public topic. The chat shows the web indicator and links only when the answer cites an accepted source. An undated source can describe a product without establishing that it is a current trend.

For location-specific research, excerpts mentioning the requested public location are ranked first. The assistant treats the mention as a clue and checks what the excerpt actually supports. International data and local product listings cannot establish local demand by themselves.

Enable INFO logging for `app.ai_research` to diagnose skipped searches, HTTP errors, timeouts, invalid responses, and empty or filtered results. Diagnostics contain only outcome categories, HTTP status codes, and result counts.

## Safe Operation and Costs

- The service constructs a client only when analysis is explicitly requested. It makes no startup request and performs no automatic retries (`attempts=1`), including for quota errors.
- Gemini 3.5 Flash-Lite and Gemini 3.8 Flash run with `LOW` thinking. Thinking tokens share the answer budget. If Gemini reports `MAX_TOKENS`, the assistant asks the user to narrow the question and records the finish reason and permitted token counts in the server log. [Gemini thinking limits](https://aistudio.google.com/docs/thinking#token-limits)
- Each request uses its own client and sends a single generation request. The assistant reports configuration, model access, quota, timeout and temporary service failures separately. Server diagnostics include status codes and failure categories without prompts, responses, raw provider errors or keys.
- Keep question text limited to business topics and omit customer or employee personal details and credentials.
- Review billing and data handling for the Gemini project used by BMS. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) · [Gemini terms](https://ai.google.dev/gemini-api/terms)

## Test in BMS

1. Open `http://localhost:5000` and sign in as an Admin or Manager.
2. Select **AI Бизнес-ассистент**. Send `Проанализируй наши расходы`, then try `Какая доля выручки ушла на аренду?` and `В каких филиалах есть товары ниже минимума?`. Compare the figures against the BMS reports and verify that new questions still work after an error.
3. Ask `Как привлечь клиентов в магазин с небольшим бюджетом?` followed by `Приведи пример.` to check general advice and continuity.
4. Ask `Какие аксессуары для телефона сейчас в тренде?` with search disabled and after enabling Tavily. Check the notice or the linked sources below the answer.
5. Sign in as an Employee and confirm the sidebar link is hidden and direct access to `/ai-assistant` is denied.

## Keep Secrets Out of Git

Use PowerShell session variables or a deployment secret manager. BMS reads the process environment. Revoke and replace any exposed key in Google AI Studio.
