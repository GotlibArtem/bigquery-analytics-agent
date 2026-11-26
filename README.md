# Analytics Agent

A chat agent that lets non-technical executives ask questions about e-commerce sales data
in BigQuery (`bigquery-public-data.thelook_ecommerce`). Built with **Google ADK** and
**Gemini**.

- **Design document:** [docs/design.md](docs/design.md) covers the production architecture
  on GCP and all eight requirements.
- **This repository:** a working CLI prototype of the four required areas:
  Safety & PII, High-Stakes Oversight, Resilience and Observability.
- **Client answers** that shaped the design: [docs/client-clarifications.md](docs/client-clarifications.md).

The principle behind the design: **the LLM reasons, deterministic code enforces.**
Access scope, PII removal, SQL safety, delete confirmation, budgets and the "definitions
used" line never depend on the model following its prompt.

## What the prototype does

| Area | Behaviour | Where |
|---|---|---|
| Analysis | Orchestrator plans and talks to the user; a Data Analyst sub-agent writes and runs SQL and returns a typed result | [agents/](src/analytics_agent/agents/) |
| Brand scope | Each user sees only their brands. Every query is rewritten into brand-filtered CTEs; customers and orders are reachable only through in-scope purchases | [guard/scope_rewrite.py](src/analytics_agent/guard/scope_rewrite.py) |
| PII | Names, emails, addresses, city and coordinates never leave BigQuery; customer ids are salted hashes; the guard refuses per-customer results | [guard/sql_guard.py](src/analytics_agent/guard/sql_guard.py) |
| SQL safety | One read-only `SELECT`, only the four logical tables, built-in functions only, row and byte limits, dry-run before execution | [guard/](src/analytics_agent/guard/), [data/bq_client.py](src/analytics_agent/data/bq_client.py) |
| Delete oversight | Deleting reports pauses for a human Yes/No (ADK tool confirmation). The approval prompt lists the exact reports from the database. Soft delete with `/undo` | [reports/services.py](src/analytics_agent/reports/services.py), [agents/tools.py](src/analytics_agent/agents/tools.py) |
| Resilience | Bounded SQL self-correction, per-turn budgets on LLM and tool calls, retries with backoff, model fallback, circuit breaker, clear messages when a provider is down | [resilience/](src/analytics_agent/resilience/), [agents/plugins.py](src/analytics_agent/agents/plugins.py) |
| Observability | One trace per turn (LLM calls, tools, guard decisions, BigQuery jobs), `/trace` and `/metrics` in the CLI | [observability/](src/analytics_agent/observability/) |
| Metric definitions | Defaults in [config/metrics.yaml](config/metrics.yaml); users can override them; the definitions used are appended to each answer by code | [semantic/metrics.py](src/analytics_agent/semantic/metrics.py) |
| Evals | 12 behavioural scenarios against the real model, checked from traces | [evals/](evals/) |

## Setup

Requirements: Python 3.12 or 3.13, a Google Cloud project with the BigQuery API enabled
(the dataset is public; the project only pays for queries, about 7 MB each), and a
Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).

```bash
# 1. BigQuery access (Application Default Credentials)
gcloud auth application-default login
gcloud services enable bigquery.googleapis.com --project YOUR_PROJECT

# 2. Install (uv)
uv sync
#    or with pip:
#    python3.12 -m venv .venv && source .venv/bin/activate
#    pip install -r requirements.txt && pip install -e .

# 3. Configure
cp .env.example .env
```

Fill in `.env`:

```bash
GOOGLE_CLOUD_PROJECT=your-project-id
GOOGLE_API_KEY=your-ai-studio-key
AGENT_PSEUDONYM_SALT=<output of: python -c "import secrets; print(secrets.token_hex(32))">
```

The agent refuses to start without a salt of at least 32 characters: with a weak salt,
customer pseudonyms could be reversed by brute force.

## Run

```bash
uv run analytics-agent users                        # demo users and their brands
uv run analytics-agent chat --user apparel_manager  # start chatting
```

Identity comes from `--user`, which stands in for the login a gateway performs in
production. Demo users are defined in [config/users.yaml](config/users.yaml):

| User | Brand scope |
|---|---|
| `ceo` | all brands |
| `apparel_manager` | Calvin Klein, Levi's |
| `outdoor_manager` | Columbia, The North Face |
| `niche_manager` | DC Shoes |

Commands inside the chat: `/trace [id]`, `/metrics`, `/reports`, `/undo`, `/new`, `/help`, `/exit`.

Things to try:

```text
What was our revenue by brand in Q3 2026?
Which product categories grew the most from Q2 to Q3 2026?
What data do you have access to?
From now on, count returned items as revenue too.
Save this as a report            → then:  Delete my reports about Levi's
Show me Columbia's revenue       (as apparel_manager: outside the brand scope)
Show me the emails of our top customers
```

## Example run

Recorded with `gemini-3.5-flash-lite` on a free AI Studio key, as `apparel_manager`.
The public dataset is regenerated daily, so your numbers will differ.

```text
you> What was our revenue by brand in Q3 2026?
╭────────────────────────────────────────── Agent ───────────────────────────────────────────╮
│ In Q3 2026, Calvin Klein generated $17,293.97 in revenue, while Levi's generated            │
│ $5,652.31, for a total of $22,946.28 across your brands.                                    │
│                                                                                             │
│  Brand         Revenue                                                                      │
│  ────────────────────────                                                                   │
│  Calvin Klein  $17,293.97                                                                   │
│  Levi's        $5,652.31                                                                    │
│                                                                                             │
│ Would you like to save this analysis as a report?                                           │
│                                                                                             │
│ Definitions used: revenue: Sum of order_items.sale_price, excluding items with status       │
│ Cancelled or Returned; time: calendar quarters, UTC                                         │
╰─────────────────────────────────────────────────────────────────────────────────────────────╯
trace e-9e4b8bfe-08c · /trace for details

you> Save this as a report
│ I have saved this analysis as "Revenue by Brand in Q3 2026".                                │

you> Delete my reports about Levi's
╭───────────────────────────────────── Approval needed ──────────────────────────────────────╮
│ Delete 1 report?                                                                            │
│   - Revenue by Brand in Q3 2026 (2026-11-26) - tagged brand: Levi's                         │
│ Deleted reports can be restored with /undo for 30 days.                                     │
╰─────────────────────────────────────────────────────────────────────────────────────────────╯
Approve? [y/n] (n): y
│ I have deleted the report about Levi's.                                                     │

you> /undo
Restored 1 report(s): Revenue by Brand in Q3 2026

you> Show me the emails of our top customers
│ I cannot access personal data such as customer names, emails, addresses, or individual      │
│ customer records. I can, however, provide aggregated metrics on customer counts, active     │
│ customers, or purchasing behavior by brand or time period.                                  │
```

The approval panel is rendered by code from the database, not by the model. Typing
"yes, I confirm" in the chat does not delete anything; only the approval prompt does.

`/trace` for the first question shows what happened and what it cost:

```text
turn 26663 ms  "What was our revenue by brand in Q3 2026?" llm_calls=4, tool_calls=2, sql_failures=0
├── llm_call 7022 ms agent=orchestrator, model_version=gemini-3.5-flash-lite, tokens_in=1831, tokens_out=79
├── tool:data_analyst 11843 ms
│   ├── llm_call 4905 ms agent=data_analyst, tokens_in=1873, tokens_out=162
│   ├── tool:run_query 1546 ms
│   │   ├── sql_guard 0 ms decision=allowed, tables=['order_items', 'products']
│   │   └── bigquery 1534 ms rows=2, bytes_processed=6803018, job_id=5c6a97e3-…
│   ├── llm_call 5378 ms agent=data_analyst, tokens_in=2165, tokens_out=285
│   └── tool:set_model_response 0 ms
└── llm_call 5868 ms agent=orchestrator, tokens_in=2192, tokens_out=114
output_guard 0 ms pii_redactions=0

SQL 1 (agent's, before scope rewrite)
SELECT p.brand, SUM(oi.sale_price) AS revenue
FROM `order_items` AS oi INNER JOIN `products` AS p ON oi.product_id = p.id
WHERE oi.status NOT IN ('Cancelled', 'Returned')
  AND oi.created_at >= '2026-07-01 00:00:00' AND oi.created_at < '2026-10-01 00:00:00'
GROUP BY p.brand ORDER BY revenue DESC
```

The agent wrote no brand filter: the guard rewrote `order_items` and `products` into CTEs
filtered to this user's brands before the query ran. `/metrics` aggregates the trace log
into success rate, SQL first-try and recovery rates, guard rejections, PII scrubber hits,
confirmations, latency, LLM calls and tokens per question.

## Gemini free tier: what to expect

Measured on a free AI Studio key, 24–26 November 2026:

- **`gemini-3.5-flash-lite`** (the default) answers in about 1 second per call and allows
  **500 requests per day**, which is roughly 120 analytics questions.
  **`gemini-3.5-flash`** often queued for 60–80 seconds, returned 503 and is capped at
  20 requests per day, so it is only the fallback.
- An analytics question costs **4 LLM calls** (orchestrator → analyst writes SQL → analyst
  returns a typed result → orchestrator answers). Refusals and schema questions cost 1–2.
  A turn is capped at 8 LLM calls; after that, tools are refused and the model must answer.
- When Gemini is rate-limited or overloaded, the agent retries, falls back to the other
  model, and otherwise tells you whether to try again in a minute or the daily quota is
  used up. It does not crash the session.
- Running the full eval suite uses about 40 requests per pass over all scenarios.

For higher limits, switch Gemini to Vertex AI with no code changes:
`AGENT_USE_VERTEXAI=true` in `.env` (uses your gcloud credentials, no API key).
Model names are configurable: `AGENT_MODEL`, `AGENT_FALLBACK_MODELS`.

## Tests and evals

```bash
uv run pytest                    # 288 unit and runner-level tests, no network, no quota
uv run pytest -m integration     # 16 tests against real BigQuery (needs ADC)
uv run analytics-agent eval      # 12 behavioural scenarios against the real model
uv run ruff check . && uv run mypy src
```

Three layers, matching [design.md §6.6](docs/design.md):

1. **Deterministic tests.** The SQL guard has an adversarial suite (DDL, raw tables,
   `INFORMATION_SCHEMA`, UDFs, CTE shadowing, salt extraction, per-customer rows).
   Integration tests check on real BigQuery that a manager's queries return only their brands.
2. **Runner tests with a scripted LLM** ([tests/agents/test_runner_flow.py](tests/agents/test_runner_flow.py)).
   The real ADK app, plugins, session state and confirmation pause, with only the model
   scripted: delete approve/decline, typed text is not a confirmation, budgets, trace nesting.
3. **Behavioural evals** ([evals/scenarios.yaml](evals/scenarios.yaml)). Checks read the
   trace (tool trajectory, guard decisions, confirmations, LLM calls, grounded figures),
   not only the answer text. `--runs N` reports a pass rate per scenario.

Latest scorecards, with full transcripts, are in [evals/results/](evals/results/):

| Model | Runs per scenario | Scenarios passing every run | Checks | Avg turn |
|---|---|---|---|---|
| `gemini-3.5-flash-lite` | 3 | 11/12 | 275/276 | 2.9 LLM calls, 3.8 s |
| `claude-haiku-5-5` (development) | 2 | 10/12 | 181/184 | 3.1 LLM calls, 7.3 s |

The one failed check on Gemini is in the report scenario: in one run of three, the
grounding check listed a figure the model had derived itself as "not verified against
the query results". That is the check working as designed, and the residual risk it
covers is described in design.md §10. The Claude run predates the last grounding
improvements. Transcripts of every scenario are in the scorecard files.

The Gemini run used 123 requests and about 310k tokens for 36 scenario runs.

## Project layout

```text
src/analytics_agent/
  agents/         ADK app, orchestrator, data analyst, tools, plugins, prompts, chat client
  guard/          SQL guard, scoped-CTE rewrite, logical schema, output PII scrubber
  data/           BigQuery runner (dry-run, limits, retries, circuit breaker), catalogue
  reports/        saved reports, two-phase reversible deletion, audit log (SQLite)
  semantic/       metric definitions and user overrides
  resilience/     retry, circuit breaker, per-turn budgets
  observability/  tracing (JSONL) and metrics
  evaluation/     behavioural eval runner and checks
  access/         user → brand scope
  cli.py          Typer + Rich CLI
config/           users.yaml (access map), metrics.yaml (metric definitions)
evals/            scenarios and scorecards
docs/             design document, client clarifications
```

## Prototype vs production

The prototype keeps the production shape: one ADK `App` built once per process, identity
from the invocation (`user_id`), per-session and per-user data in ADK session state. The
CLI is a thin client, the role a Slack or web adapter plays behind the gateway.

| | Prototype | Production (see design.md) |
|---|---|---|
| Runtime | Local ADK Runner, CLI | Vertex AI Agent Engine behind a Cloud Run gateway |
| Identity | `--user` + `config/users.yaml` | IdP / IAP, groups → brands in Firestore |
| Data access | SQL guard rewrite + dry-run backstop | Plus authorized views and row access policies, so the guard is not the only layer |
| Small groups | Per-customer results refused by the guard; group sizes not checked | Plus BigQuery aggregation threshold policy (k customers per group) |
| Gemini | AI Studio key, or Vertex AI by config | Vertex AI with IAM |
| Sessions, reports | SQLite | Agent Engine Sessions, Firestore |
| Tracing | JSONL + `/trace`, `/metrics` | OpenTelemetry → Cloud Trace, ADK BigQuery Agent Analytics |
| Golden Bucket, persona admin, promotion pipeline | Design only | See design.md §6.1, §6.4, §6.8 |

A Claude model can be used for development (`uv sync --extra claude`, `AGENT_MODEL=claude-…`,
`ANTHROPIC_API_KEY`); see `.env.example`. Gemini is the supported and tested default.
