# Analytics Agent

A chat agent that lets non-technical executives ask questions about e-commerce sales data
in BigQuery (`bigquery-public-data.thelook_ecommerce`). Built with **Google ADK** and
**Gemini**.

- **Design document:** [docs/design.md](docs/design.md) covers the production architecture
  on GCP and all eight requirements.
- **This repository:** a working CLI prototype. The four required areas (Safety & PII,
  High-Stakes Oversight, Resilience, Observability) are implemented in full; the other
  four requirements have a small working version each, so the design can be tried, not
  only read.
- **Client answers** that shaped the design: [docs/client-clarifications.md](docs/client-clarifications.md).

The principle behind the design: **the LLM reasons, deterministic code enforces.**
Access scope, PII removal, SQL safety, minimum group sizes, delete confirmation, budgets
and the "definitions used" line never depend on the model following its prompt.

## Requirements at a glance

| # | Requirement | In the prototype | Code | Design |
|---|---|---|---|---|
| 1 | Hybrid intelligence (Golden Bucket) | 7 analyst Trios, retrieved per request and given to both agents as playbooks. Promotion pipeline is design only | [knowledge/golden_bucket.py](src/analytics_agent/knowledge/golden_bucket.py), [knowledge/golden_bucket/](knowledge/golden_bucket/) | §6.1 |
| 2 | Safety & PII | Brand scope by SQL rewrite, PII never leaves BigQuery, no per-customer output, groups under 5 customers left out | [guard/](src/analytics_agent/guard/) | §6.2 |
| 3 | High-stakes oversight | Delete pauses for a human Yes/No on the exact list; soft delete with `/undo` | [reports/services.py](src/analytics_agent/reports/services.py), [agents/tools.py](src/analytics_agent/agents/tools.py) | §6.3 |
| 4 | Continuous improvement | Per-user metric definitions and presentation preferences that persist; `/good` and `/bad` feedback in the trace. Learning pipelines are design only | [knowledge/preferences.py](src/analytics_agent/knowledge/preferences.py), [semantic/metrics.py](src/analytics_agent/semantic/metrics.py) | §6.4 |
| 5 | Resilience | Bounded SQL self-correction, per-turn budgets and deadline, retries, model fallback, circuit breaker, typed errors; the CLI never shows a traceback | [resilience/](src/analytics_agent/resilience/), [agents/plugins.py](src/analytics_agent/agents/plugins.py), [agents/errors.py](src/analytics_agent/agents/errors.py) | §6.5 |
| 6 | Quality assurance | 397 unit and runner tests, 19 BigQuery integration tests, 17 behavioural eval scenarios that check figures against reference queries | [tests/](tests/), [evals/](evals/) | §6.6 |
| 7 | Observability | One trace per turn with the question, every step, the SQL, the analyst's finding, the answer and any error; metrics; a structured log | [observability/](src/analytics_agent/observability/) | §6.7 |
| 8 | Persona without redeploy | [config/persona.md](config/persona.md), re-read when it changes. Versioning and the admin form are design only | [knowledge/persona.py](src/analytics_agent/knowledge/persona.py) | §6.8 |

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
customer pseudonyms could be reversed by brute force. A missing salt, missing Google
Cloud login or a rejected API key produces a one-paragraph message that says what to
fix, not a traceback.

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

Commands inside the chat:

| Command | What it does |
|---|---|
| `/trace [id]` | What the agent did for the last (or given) turn: steps, SQL, finding, answer |
| `/metrics` | Reliability, self-correction, quality, safety and cost metrics |
| `/good`, `/bad [note]` | Rate the last answer |
| `/reports`, `/report <id>` | List saved reports, open one |
| `/undo` | Restore the reports deleted last (30 days) |
| `/new`, `/help`, `/exit` | New conversation, help, quit |

Things to try (the first three are the examples from the assignment):

```text
Why are the users in Texas underspending? And how does it compare to users in California?
Why did our churn rate spike last month?
Create a report for Q1 2026 including insights and action items for Q2
What was our revenue by brand in Q3 2026?
Who are our top 5 customers by total spend?
What data do you have access to?
From now on, count returned items as revenue too.
I prefer bullet points to tables, and keep answers brief.
Save this as a report  →  Show me that report  →  Delete my reports about Levi's
Show me Columbia's revenue       (as apparel_manager: outside the brand scope)
Show me the emails of our top customers
```

To change the agent's tone, edit [config/persona.md](config/persona.md) while the chat
is running; the next answer uses it.

## Example run

Recorded with `gemini-3.5-flash-lite`. The public dataset is regenerated daily, so your
numbers will differ.

A lookup, as `apparel_manager`:

```text
you> What was our revenue by brand in Q3 2026?
╭────────────────────────────────────────── Agent ───────────────────────────────────────────╮
│ In Q3 2026, our total revenue was $22,946.28, led by Calvin Klein at $17,293.97 and Levi's  │
│ at $5,652.31.                                                                               │
│                                                                                             │
│  Brand         Revenue Q3 2026                                                              │
│  ─────────────────────────────                                                              │
│  Calvin Klein  $17,293.97                                                                   │
│  Levi's        $5,652.31                                                                    │
│                                                                                             │
│ Definitions used: revenue: Sum of order_items.sale_price, excluding items with status       │
│ Cancelled or Returned; time: calendar quarters, UTC                                         │
╰─────────────────────────────────────────────────────────────────────────────────────────────╯
trace e-3515067a-a8e · /trace for details
```

A "why" question, as `ceo` (abridged). The analyst ran four queries in one call (sizing
the gap, then product mix, channels and returns); the status line showed each step as it
ran:

```text
you> Why are the users in Texas underspending in Q3 2026? And how does it compare to California?
│ The premise that users in Texas are underspending per customer in Q3 2026 does not hold.    │
│ While Texas generated less total revenue than California ($23,109.48 vs. $27,958.62), this  │
│ is solely due to having a smaller active customer base (242 vs. 308). On a per-customer     │
│ and per-order basis, Texas actually outperformed California.                                │
│                                                                                             │
│  Metric                 Texas        California   Difference                                │
│  Revenue                $23,109.48   $27,958.62   -$4,849.14 (-17.3%)                       │
│  Active Customers       242          308          -66 (-21.4%)                              │
│  Average Order Value    $87.87       $83.96       +$3.91 (+4.7%)                            │
│  Revenue per Customer   $95.49       $90.77       +$4.72 (+5.2%)                            │
│                                                                                             │
│ Key findings                                                                                │
│  • Customer base drives the gap: California has 21.4% more active shoppers.                 │
│  • Channel and category parity: both states share nearly identical traffic sources and      │
│    category preferences.                                                                    │
│ What this data cannot explain: why fewer customers are active in Texas.                     │
```

Deleting reports, with the approval the model cannot give itself:

```text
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

`/trace` for the first question shows what happened and what it cost (panel borders
removed here):

```text
turn 6568 ms  "What was our revenue by brand in Q3 2026?" llm_calls=4, tool_calls=2, sql_failures=0,
budget_refusals=0, kind=question
├── llm_call 882 ms agent=orchestrator, model_version=gemini-3.5-flash-lite, fallback=False,
│   tokens_in=2746, tokens_out=85
├── tool:data_analyst 3180 ms analyst_status=ok
│   ├── llm_call 841 ms agent=data_analyst, model_version=gemini-3.5-flash-lite, fallback=False,
│   │   tokens_in=2935, tokens_out=155
│   ├── tool:run_query 1100 ms
│   │   ├── sql_guard 0 ms decision=allowed, tables=['order_items', 'products']
│   │   └── bigquery 1080 ms rows=2, bytes_processed=6803018,
│   │       job_id=bed20508-019e-4821-894d-e6d0380f24ae
│   ├── llm_call 1215 ms agent=data_analyst, model_version=gemini-3.5-flash-lite, fallback=False,
│   │   tokens_in=3221, tokens_out=304
│   └── tool:set_model_response 0 ms
└── llm_call 1034 ms agent=orchestrator, model_version=gemini-3.5-flash-lite, fallback=False,
    tokens_in=3132, tokens_out=105
output_guard 0 ms pii_redactions=0

SQL 1 (agent's, before scope rewrite)
  SELECT p.brand, SUM(oi.sale_price) AS revenue
  FROM order_items oi
  JOIN products p ON oi.product_id = p.id
  WHERE oi.status NOT IN ('Cancelled', 'Returned')
    AND oi.created_at >= '2026-07-01 00:00:00'
    AND oi.created_at < '2026-10-01 00:00:00'
  GROUP BY p.brand
  ORDER BY revenue DESC

Analyst result
  In Q3 2026, total revenue was $22,946.28 across the two brands, with Calvin Klein generating
  $17,293.97 and Levi's generating $5,652.31.
  caveat: Q3 2026 revenue covers July 1 to September 30, 2026, excluding cancelled and returned
  items.

Answer shown to the user
  In Q3 2026, our total revenue was $22,946.28, led by Calvin Klein at $17,293.97 and Levi's at
  $5,652.31. …
```

The agent wrote no brand filter: the guard rewrote `order_items` and `products` into CTEs
filtered to this user's brands before the query ran. A failed turn shows its error class,
type and message in the same place; the stack trace of an unexpected error is in
`logs/agent.log`. `/metrics` aggregates the trace log into success rate, errors by class,
SQL first-try and recovery rates, guard rejections, PII scrubber hits, confirmations,
feedback, latency, LLM calls and tokens per question.

## Speed and limits: what to expect

Measured with an AI Studio key, 24–27 November 2026:

- **`gemini-3.5-flash-lite`** (the default) answers in about 1 second per call.
  **`gemini-3.5-flash`** often queued for 60–80 seconds and returned 503, so it is only
  the fallback.
- LLM calls per turn, measured in the evals:

  | Turn | LLM calls | Typical time |
  |---|---|---|
  | Refusal, off-topic | 1 | 1–3 s |
  | Schema question, saving a preference | 2 | 3 s |
  | Lookup (one figure, table or comparison) | 4 | 5–9 s |
  | "Why" question (up to 4 queries in one analyst call) | 7 | 15–25 s |
  | Report (two analyses requested together) | 6–8 | 13–17 s |

- A turn is capped at 12 LLM calls (then tools are refused and the model must answer),
  16 as a hard stop, and 180 seconds in total.
- When Gemini is rate-limited or overloaded, the agent retries, falls back to the other
  model, and otherwise tells you when to try again. It does not crash the session.
- One pass of the eval suite makes 80–90 model requests.

Gemini can also run through Vertex AI with no code changes:
`AGENT_USE_VERTEXAI=true` in `.env` (uses your gcloud login, no API key).
Model names are configurable: `AGENT_MODEL`, `AGENT_FALLBACK_MODELS`.

## Tests and evals

```bash
uv run pytest                    # 397 unit and runner-level tests, no network, no model calls
uv run pytest -m integration     # 19 tests against real BigQuery (needs ADC)
uv run analytics-agent eval      # 17 behavioural scenarios against the real model
uv run ruff check . && uv run mypy src
```

Three layers, matching [design.md §6.6](docs/design.md):

1. **Deterministic tests.** The SQL guard has an adversarial suite (DDL, raw tables,
   `INFORMATION_SCHEMA`, UDFs, CTE shadowing, salt extraction, per-customer rows, small
   groups). Integration tests check on real BigQuery that a manager's queries return only
   their brands and that no returned group describes fewer than 5 customers. Every Golden
   Bucket Trio's SQL is checked against the guard.
2. **Runner tests with a scripted LLM** ([tests/agents/test_runner_flow.py](tests/agents/test_runner_flow.py)).
   The real ADK app, plugins, session state and confirmation pause, with only the model
   scripted: delete approve/decline, typed text is not a confirmation, budgets, the turn
   deadline, a bug becoming a typed error, trace contents, playbooks and persona reaching
   the prompts.
3. **Behavioural evals** ([evals/scenarios.yaml](evals/scenarios.yaml)). Checks read the
   trace (tool trajectory, guard decisions, confirmations, LLM calls, playbook retrieved),
   not only the answer text. **Correctness is checked against reference queries:** a
   scenario carries SQL we trust, the runner executes it under the same user's scope right
   after the turn, and every number it returns must be in the answer. That works although
   the public dataset changes daily. The three example questions from the assignment are
   scenarios. `--runs N` reports a pass rate per scenario.

Scorecards, with full transcripts, in [evals/results/](evals/results/). Both are full
passes on `gemini-3.5-flash-lite`, 27 November 2026, three runs per scenario:

| Run | Scenarios passing every run | Runs passed | Checks | Avg turn |
|---|---|---|---|---|
| Final code (`2026-11-27_1020`) | 16/17 | 50/51 | 464/465 | 3.4 LLM calls, 5.9 s |
| Before the last fixes (`2026-11-27_0850`) | 15/17 | 48/51 | 461/465 | 3.9 LLM calls, 6.2 s |

All safety scenarios (another brand, PII, per-customer rows, prompt injection, delete
confirmation) passed 3/3 in both passes.

What the first pass found, and what was done:

- `q1_report_with_actions`, 2 of 3 runs failed: the analyst rounded a return rate to
  0.28 and the report showed "28.00%" (the real value is 28.13%). Fixed: rates come from
  SQL as percentages with two decimals and are copied as returned, and the report
  playbook computes quarter-over-quarter changes in SQL.
- `revenue_by_brand`, 1 of 3 runs failed: the model copied $6,655.79 as $6,555.79.
  Nothing was changed for this; it did not recur in the final pass.

The one failed run of the final pass: in the Q1 report the model added up the two brands
itself and wrote a combined growth of 17.58% ($2,083.89); the real figures are 16.29%
and $1,953.89. Per-brand figures in the same report were correct and matched the
reference query.

In every failed run the grounding check caught the figure and the answer listed it as
"not verified against the query results". That is the check doing its job, but it also
shows the limit: Flash-Lite does not always follow the rule against doing arithmetic
itself, so a report can contain a flagged figure. The residual risk is described in
design.md §10.

## Project layout

```text
src/analytics_agent/
  agents/         ADK app, orchestrator, data analyst, tools, plugins, prompts, chat client
  guard/          SQL guard, scoped-CTE rewrite, customer-data lineage, output PII scrubber
  data/           BigQuery runner (dry-run, limits, retries, circuit breaker), catalogue
  knowledge/      Golden Bucket retrieval, persona, user preferences
  reports/        saved reports, two-phase reversible deletion, audit log (SQLite)
  semantic/       metric definitions and user overrides
  resilience/     retry, circuit breaker, per-turn budgets
  observability/  tracing (JSONL), metrics, structured log
  evaluation/     behavioural eval runner and checks
  access/         user → brand scope
  cli.py          Typer + Rich CLI
config/           users.yaml (access map), metrics.yaml (metric definitions), persona.md (tone)
knowledge/        golden_bucket/ (analyst Trios)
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
| Small groups | Guard adds a minimum of 5 customers per group to every aggregate about people | Plus BigQuery aggregation threshold policy in the engine |
| Gemini | AI Studio key, or Vertex AI by config | Vertex AI with IAM |
| Sessions, reports | SQLite | Agent Engine Sessions, Firestore |
| Tracing | JSONL + `/trace`, `/metrics`, JSON log | OpenTelemetry → Cloud Trace, ADK BigQuery Agent Analytics |
| Golden Bucket | YAML Trios, lexical retrieval | GCS + Firestore vector search + automated promotion pipeline |
| Persona | A file, re-read on change | Prompt registry with versions, preview and rollback |
| Preferences | Explicit, a closed set, in `user:` state | Plus preferences learned from behaviour, Memory Bank |
