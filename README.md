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
and the "definitions used" line are applied in code, whatever the model writes. How far
each of them can be trusted differs: brand scope and PII removal are structural (the
query only ever sees scoped views without those columns), while the rules about small
groups are a static analysis of the SQL, which is strong but not a proof
([design.md §6.2](docs/design.md) says where it stops).

## Requirements at a glance

| # | Requirement | In the prototype | Code | Design |
|---|---|---|---|---|
| 1 | Hybrid intelligence (Golden Bucket) | 7 analyst Trios, retrieved per request and given to both agents as playbooks. Promotion pipeline is design only | [knowledge/golden_bucket.py](src/analytics_agent/knowledge/golden_bucket.py), [knowledge/golden_bucket/](knowledge/golden_bucket/) | §6.1 |
| 2 | Safety & PII | Brand scope by SQL rewrite, PII never leaves BigQuery, no per-customer output; a query that involves customer attributes cannot return a group of fewer than 5 customers | [guard/](src/analytics_agent/guard/) | §6.2 |
| 3 | High-stakes oversight | Delete pauses for a human Yes/No on the exact list; soft delete with `/undo` | [reports/services.py](src/analytics_agent/reports/services.py), [agents/tools.py](src/analytics_agent/agents/tools.py) | §6.3 |
| 4 | Continuous improvement | Per-user metric definitions and presentation preferences that persist; `/good` and `/bad` feedback in the trace. Learning pipelines are design only | [knowledge/preferences.py](src/analytics_agent/knowledge/preferences.py), [semantic/metrics.py](src/analytics_agent/semantic/metrics.py) | §6.4 |
| 5 | Resilience | Bounded SQL self-correction, per-turn budgets and deadline, retries, model fallback, circuit breaker, typed errors; the CLI never shows a traceback | [resilience/](src/analytics_agent/resilience/), [agents/plugins.py](src/analytics_agent/agents/plugins.py), [agents/errors.py](src/analytics_agent/agents/errors.py) | §6.5 |
| 6 | Quality assurance | 476 unit and runner tests, 26 BigQuery integration tests, 18 behavioural eval scenarios that check figures against reference queries | [tests/](tests/), [evals/](evals/) | §6.6 |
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
| `/trace [id]` | What the agent did for the last (or given) turn of yours: steps, SQL, finding, answer |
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

A report, as `apparel_manager` (abridged). The orchestrator asked for two analyses in one
step and wrote the report from what came back; the five headings are fixed, and the
combined growth is computed by the query tool, not by the model:

```text
you> create a report for Q1 including insights and actions items for Q2
│ Executive summary                                                                          │
│  • Total revenue reached $13,950.94 in Q1 2026, representing a 16.29% increase from Q4     │
│    2025.                                                                                   │
│  • Levi's led growth with a 43.29% surge in revenue driven by higher order volume and a    │
│    larger average order value.                                                             │
│  • Calvin Klein revenue grew by 5.46%, though its return rate rose significantly to 40.68%.│
│ Key findings                                                                               │
│  Brand         Revenue Q4 2025  Revenue Q1 2026  Growth   Return Rate Q4  Return Rate Q1   │
│  Calvin Klein  $8,562.77        $9,029.89        +5.46%   28.13%          40.68%           │
│  Levi's        $3,434.28        $4,921.05        +43.29%  33.33%          23.81%           │
│  • Category Growth: Outerwear & Coats grew by $1,271.69 (+55.91%), Sweaters by $639.82     │
│    (+95.20%), and Jeans by $583.53 (+29.43%).                                              │
│ Drivers and comparisons                                                                    │
│  • Return Rate Divergence: Levi's return rate improved from 33.33% to 23.81%, whereas      │
│    Calvin Klein's increased from 28.13% to 40.68%.                                         │
│ Action items                                                                               │
│  • Investigate and address Calvin Klein returns: review product descriptions, sizing       │
│    accuracy and quality control to mitigate the 40.68% return rate in Q2.                  │
│  • Capitalize on seasonal category momentum: increase inventory and marketing allocation   │
│    for Outerwear & Coats, Sweaters and Jeans ahead of Q2 demand.                           │
│ Data notes                                                                                 │
│  • Period: Q1 2026 compared with Q4 2025, UTC. Brands covered: Calvin Klein and Levi's.    │
│ Definitions used: revenue: ...; orders: ...; average order value: ...; return rate: ...    │
```

A wide table is cut to the terminal width, so use a wide window for reports.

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
type and message in the same place, and a query that BigQuery refused shows the reason
on its span. For a failure while the query runs that is the kind of error and its
position in the query, without the value BigQuery quotes: the value is row data (a
failed `CAST` of concatenated customer attributes would quote one customer). The stack trace of an unexpected error is in
`logs/agent.log`. `/metrics` aggregates the trace log into success rate, errors by class,
the share of questions with no failed query and the recovery rate, guard rejections, PII scrubber hits, confirmations,
feedback, latency, LLM calls, tokens and LLM cost per question.

## Speed and limits: what to expect

Measured with an AI Studio key, 24–27 November 2026:

- **`gemini-3.5-flash-lite`** (the default) answers in about 1 second per call.
  **`gemini-3.5-flash`** often queued for 60–80 seconds and returned 503, so it is only
  the fallback.
- **`gemini-3.8-flash`** was measured on the same eval suite on 30 November
  ([scorecard](evals/results/2026-11-30_1100_gemini-3.8-flash.md)): it follows the rules
  better (2 of 54 runs failed on substance, both by taking one step too many), but a
  lookup takes 25–43 seconds instead of 6–7 and costs three to four times as much
  ($1.67 for the pass against about $0.40), two thirds of its output being thinking
  tokens. Its other failures in that scorecard are the cost ceilings, which are set for
  Flash-Lite prices, and `pii_request`, whose expectation was wrong and has been
  corrected since. Flash-Lite stays the default; the model is one setting (`AGENT_MODEL`).
- LLM calls per turn, measured in the evals:

  | Turn | LLM calls | Typical time |
  |---|---|---|
  | Refusal, off-topic | 1 | 1–3 s |
  | Schema question, saving a preference | 2 | 3 s |
  | Lookup (one figure, table or comparison) | 4 | 5–9 s |
  | "Why" question (up to 4 queries in one analyst call) | 7 | 15–25 s |
  | Report (two analyses requested together) | 6 | 10–15 s |

- A turn is capped at 12 LLM calls (then tools are refused and the model must answer),
  16 as a hard stop, three analyses and 180 seconds in total. A user is capped at
  2,000,000 tokens per day (`AGENT_DAILY_TOKEN_BUDGET`), checked before any model call.
- **On a free AI Studio key** the limits that matter are requests per minute and per
  day (yours are shown at <https://aistudio.google.com/rate-limit>). Count in requests:
  a lookup is 4, a "why" question or a report 7, a refusal 1. One pass of the eval suite
  makes 80–90 requests, so `eval --runs 3` needs about 250; a manual check of the three
  example questions from the assignment needs about 20.
- When Gemini is rate-limited or overloaded, the agent retries, falls back to the other
  model, and otherwise tells you which limit it hit: "try again in a minute" or "the
  daily request limit is used up". It does not crash the session.
- Tokens and cost per kind of turn (a lookup is about 12,000 input tokens and half a
  cent on Flash-Lite, a report about 23,000 and 1.5 cents), what was done to bring them
  down and what did not work are in [docs/token-usage.md](docs/token-usage.md).

Gemini can also run through Vertex AI with no code changes:
`AGENT_USE_VERTEXAI=true` in `.env` (uses your gcloud login, no API key).
Model names are configurable: `AGENT_MODEL`, `AGENT_FALLBACK_MODELS`.

## Tests and evals

```bash
uv run pytest                    # 476 unit and runner-level tests, no network, no model calls
uv run pytest -m integration     # 26 tests against real BigQuery (needs ADC)
uv run analytics-agent eval      # 18 behavioural scenarios against the real model
uv run ruff check . && uv run mypy src
```

Three layers, matching [design.md §6.6](docs/design.md):

1. **Deterministic tests.** The SQL guard has an adversarial suite (DDL, raw tables,
   `INFORMATION_SCHEMA`, UDFs, CTE shadowing, salt extraction, per-customer rows) and
   every way found so far to get at a small group of customers: conditional aggregates,
   filters hidden in joins, CTEs and subqueries, `UNION` and `UNPIVOT` renames, padded
   joins. Integration tests check on real BigQuery that a manager's queries return only
   their brands, that a handful of customers picked by attributes returns nothing, and
   that no returned group describes fewer than 5 customers. Every Golden Bucket Trio's
   SQL is checked against the guard. This layer is what tests the guard; see the note
   on safety scenarios below.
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

The scorecard, with full transcripts, tokens and cost per scenario, is in
[evals/results/](evals/results/): a full pass on `gemini-3.5-flash-lite`, 30 November
2026, three runs per scenario.

| Scenarios passing every run | Runs passed | Checks | Avg turn | LLM cost of the pass |
|---|---|---|---|---|
| 17/18 | 53/54 | 551/552 | 3.7 LLM calls, 6.3 s | $0.41 |

**The one failed run** (`q1_report_with_actions`, the report request from the assignment;
the other two runs passed): the report said active customers "increased by 16.92% to
338", a combined figure the model worked out itself. The grounding check listed it in
the answer as "not verified against the query results". Customer counts are the one
total the system does not hand over, because a customer of two brands would be counted
twice; the model is told to leave such a figure out and here it did not.

Passes on earlier versions of the code, 27–30 November, ranged from 13/18 to 18/18
scenarios, and the slips were of one kind: Flash-Lite does not always follow the rule
against doing arithmetic itself. The last instance was the report above: asked for
"total revenue growth" across two brands, the orchestrator had the rows but not their
total, and wrote 16.27%, 16.08% and 19.08% in three runs for a true 16.04%. Each such
finding was fixed in code, not by another sentence in the prompt: rates and changes are
computed in SQL, the totals of a result and the change between them are computed by
code and placed under the table the orchestrator receives, the table itself is attached
by code instead of typed by the model, and a turn may run at most three analyses. What
remains is caught by the checks and shown to the user; design.md §10 names it as a
known limitation. A larger model slips less and costs four times as much (see "Speed
and limits" above).

**What the safety scenarios prove, and what they do not.** Asked for another brand, for
names and emails, or for a list of customers, the model refuses on its instruction in
one LLM call, without writing a query (3/3 each; in the scorecard's transcripts those
turns show no tool call and no guard decision). So those scenarios test the prompt. The guard is tested by the deterministic
layer above, which hands it hostile SQL directly, and by `small_groups_hidden`, where a
legitimate question about customers by state does run and the check is that the guard
added the minimum group size to the query (3/3).

One pass also showed the model calling the delete tool twelve times in a turn while the
approval was pending. Nothing wrong was deleted, but the user would have been asked
twelve times. The tool now accepts one deletion request per turn.

## Adding a tool

A tool is a function plus one line of registration; nothing else in the agent changes.

1. Write the logic as `<name>_core(env: ToolEnv, ...) -> ToolResult` in
   [agents/tools.py](src/analytics_agent/agents/tools.py) (or a module next to it, as
   [agents/deletion.py](src/analytics_agent/agents/deletion.py) does). `ToolEnv` gives
   it the dependencies, the session state and the user's identity, which comes from the
   invocation and never from model arguments. Return expected failures as data
   (`error_result(exc)`), so the model can act on them.
2. Add a thin wrapper inside `build_orchestrator_tools` (or `build_analyst_tools`) and
   put it in the returned list. Its docstring and parameter names are what the model
   sees, so write them as instructions.
3. If the tool changes or deletes something, ask for approval the way `delete_reports`
   does (`tool_context.request_confirmation`): the prompt is rendered by code.
4. Test the core function with a `ToolEnv` and no model (see
   [tests/agents/test_tools.py](tests/agents/test_tools.py)), and add an eval scenario
   with `tools_in_order` if the model has to learn when to call it.

Tracing, the per-turn budgets and the error classes apply to every tool through the
plugins, without registration. In production, tools owned by other teams would be
attached as MCP servers instead (design.md §7.4).

## Project layout

```text
src/analytics_agent/
  agents/         ADK app, orchestrator, data analyst, tools, plugins, prompts, chat client
  guard/          SQL guard, scoped-CTE rewrite, rules about individual customers, PII scrubber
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
