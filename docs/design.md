# Retail Data Analysis Agent: High-Level Design

> **Status:** v1.0 · **Author:** Artem Gotlib · **Client:** OpsFleet
> Clarifications agreed with the client are in [client-clarifications.md](client-clarifications.md).

## 0. TL;DR

A conversational analytics agent for non-technical executives, built on **GCP** with **Google ADK + Gemini**, querying **BigQuery**.

The design rests on one principle: **the LLM reasons, deterministic code enforces.**
- **The LLM** interprets questions, plans multi-step analysis and writes the narrative.
- **Code** enforces everything that must never go wrong: brand-level access scope, PII masking, SQL safety, cost limits, the delete-confirmation flow, and the metric definitions stated in each answer.

The prompt is never a security boundary.

| | Production design | Prototype (this repo) |
|---|---|---|
| Interface | Slack / web via Cloud Run gateway | CLI (Typer + Rich) |
| Agent runtime | Vertex AI Agent Engine (ADK) | ADK `Runner`, local process |
| LLM | Gemini on Vertex AI (Flash / Flash-Lite / Pro tiers) | Gemini Flash-Lite via AI Studio key; Vertex AI by config |
| Data | BigQuery authorized views + row access policies | BigQuery public dataset + SQL guard rewrite |
| App state | Firestore (reports, preferences, prompt registry, Trio vectors) | SQLite |
| Golden Bucket | GCS + Firestore vector search + promotion pipeline | 7 Trios in YAML, lexical retrieval, given to both agents as playbooks |
| Observability | OpenTelemetry → Cloud Trace, ADK BigQuery Agent Analytics, Cloud Monitoring | OTel-style spans → JSONL + `/trace` and `/metrics` CLI commands, structured log |
| Quality | Eval suite in CI, canary releases, online judging | Unit, runner and BigQuery tests, plus behavioural evals against the real model with reference-query checks (§6.6) |

The prototype implements **Safety & PII, High-Stakes Oversight, Resilience and Observability** in full (as agreed with the client), plus the core chat and report capabilities and a behavioural eval suite. The other four requirements each have a small working version, so the design can be tried and not only read: a Golden Bucket of analyst Trios with retrieval (§6.1), per-user metric definitions and presentation preferences (§6.4), reference-query checks in the evals (§6.6) and a persona file that takes effect without a restart (§6.8). Their production machinery (the promotion pipeline, learning from behaviour, the LLM judge, the prompt registry and admin form) is design-only. Each requirement section below ends with an explicit **In the prototype** line.

The prototype keeps the production shape: one ADK `App` built once per process, identity taken from the invocation, and per-session and per-user data in ADK session state. The CLI is a thin client, the role a Slack or web adapter plays behind the gateway.

### If you have five minutes

| To see | Read |
|---|---|
| The architecture in one picture | §2, the diagram |
| How a brand manager is kept inside their brands, and PII out of answers | §6.2, the first table |
| How a deletion is confirmed by a human | §6.3 |
| What happens when the model or BigQuery fails | §6.5, the table of budgets |
| What was measured (pass rates, cost, latency) and what is still weak | §6.5 "What testing taught us", §6.6 the table of eval findings, §7.7, §10 |

### Key assumptions

Confirmed with the client (see [client-clarifications.md](client-clarifications.md)):
- Access is scoped by **brand**: each manager owns one or more brands, and the CEO sees everything. Customer and order data are visible only through purchases of in-scope products.
- Metric defaults: revenue excludes cancelled and returned items; churn means no purchase in 90 days (a customer churns on the day the 90 days are up, §6.9); quarters are calendar quarters in UTC. The definition used is stated in every answer, and users can override it.
- "Client X" in delete requests means any entity named in a report, e.g. a brand or category.

Our own assumptions:
- **Users:** tens to a few hundred executives, with low concurrency.
- **Latency targets:** a few seconds for simple questions, up to about 1 minute for multi-step reports, with progress streamed to the user.
- **Production channel:** Slack first, then web. The core is channel-agnostic.
- **Identity:** the manager-to-brand mapping comes from the company IdP groups, mirrored in an access table.
- **Data freshness:** the dataset is refreshed continuously, so answers report the data period and time zone (UTC).

---

## 1. Design principles

1. **Deterministic guardrails, probabilistic reasoning.** Access scope, PII, SQL validation and confirmation all live in code. The LLM has no tool that can bypass them.
2. **PII never enters the LLM context.** Masking happens *before* data reaches the model, not only on the output. This removes the leak at its source and keeps raw PII away from the model provider.
3. **Agent only where reasoning is needed.** Anything with a fixed procedure is a plain function or a workflow step (§5.3).
4. **Every loop has a budget.** LLM calls, tool calls, SQL corrections and BigQuery bytes are all capped per turn. A failing agent degrades into an honest answer, not into an infinite loop or a surprise bill.
5. **One core, many adapters.** The agent core is a library. CLI, Slack and web are thin adapters, and new capabilities are new tools (MCP), not new agents.
6. **Everything is traceable.** Every turn has a `trace_id` that reconstructs the full message, tool-call and SQL history.
7. **The model does no arithmetic and states no policy.** Figures come from SQL or from totals computed in code; metric definitions in the answer are appended by code. The evals showed why: models added up totals wrongly and invented explanations (§6.6).

---

## 2. Architecture (production)

```mermaid
flowchart LR
  subgraph Clients
    SL[Slack app]
    WEB[Web app]
    CLI[CLI - prototype]
  end

  subgraph Edge["Edge - Cloud Run"]
    GW["API Gateway<br/>FastAPI<br/>authN · rate limit"]
  end

  subgraph Agent["Vertex AI Agent Engine - ADK"]
    IG["Input Guard<br/>Model Armor + topic classifier"]
    ORC["Orchestrator Agent<br/>Gemini Flash"]
    ANA["Data Analyst Agent<br/>Gemini Flash - AgentTool"]
    SQLG["SQL Guard<br/>sqlglot: validate · scope rewrite · PII deny"]
    OG["Output Guard<br/>PII scrubber · grounding check"]
    TOOLS["Tools via MCP<br/>reports · preferences · knowledge<br/>future: charts · email · web search"]
    TEL["Telemetry plugins - Runner-wide<br/>OTel exporter · BQ Agent Analytics"]
  end

  subgraph Data["Data plane"]
    BQV[("BigQuery<br/>secure dataset:<br/>authorized views, PII-free")]
    BQR[("BigQuery<br/>raw thelook_ecommerce")]
  end

  subgraph State["State & knowledge"]
    FS[("Firestore<br/>reports · preferences ·<br/>access map · prompt registry ·<br/>Trio vectors")]
    GCS[("GCS<br/>Golden Bucket - raw Trios")]
    MB[("Agent Engine<br/>Sessions + Memory Bank")]
  end

  subgraph Ops["Observability & learning"]
    OT["Cloud Trace / Logging / Monitoring"]
    BQA[("BigQuery<br/>agent analytics events")]
    PIPE["Cloud Run Jobs<br/>Trio promotion · failure mining · evals"]
    ADMIN["Persona Admin UI<br/>non-developers"]
  end

  SL & WEB & CLI --> GW --> IG --> ORC
  ORC <--> ANA
  ANA --> SQLG --> BQV
  BQR -. "views only, agent SA has no raw access" .-> BQV
  ORC --> TOOLS --> FS
  ORC --> OG --> GW
  ANA -- "retrieve Trios" --> FS
  ORC <--> MB
  GCS --> PIPE --> FS
  BQA -- "failure mining · eval sets" --> PIPE
  ADMIN --> FS
  TEL -. "spans · metrics · logs" .-> OT
  TEL -. "every agent / tool / LLM event" .-> BQA
```

### 2.1 Component catalogue

| Component | Service | Responsibility | Why this choice |
|---|---|---|---|
| API Gateway | **Cloud Run** (FastAPI) | AuthN (Google Workspace OIDC / IAP), per-user rate limits, streaming to clients. Passes the verified `user_id` to the agent runtime | Stateless, scales to zero, easy Slack/web adapters. Keeps auth out of the agent runtime |
| Agent runtime | **Vertex AI Agent Engine** running ADK | Hosts one `App` for all users; managed sessions, Memory Bank, autoscaling. Tools resolve the brand scope from the invocation's `user_id` through the access map | Native ADK target, no infrastructure for session state, built-in tracing |
| Input Guard | **Model Armor** + Flash-Lite classifier | Prompt-injection and jailbreak screening; "is this an analytics question?" | Managed GCP service for prompt screening. The cheap classifier handles domain scoping |
| Orchestrator Agent | ADK `LlmAgent`, Gemini Flash | Conversation, intent clarification, planning, reports, preference handling | The only component that needs open-ended reasoning across turns |
| Data Analyst Agent | ADK `LlmAgent` wrapped as `AgentTool`, with typed input and output schemas | Text-to-SQL, self-correction, returns a typed `AnalysisResult` | Context isolation: schemas, SQL retries and raw rows stay out of the main conversation (§5.2) |
| SQL Guard | Python + **sqlglot** | Parse, table and function allow-lists, scope rewrite, PII and per-customer-output deny, LIMIT injection; the runner adds a dry-run cost and referenced-tables check | Deterministic AST-level enforcement, unit-tested against a growing list of bypass attempts. One layer of several: the scoped views and, in production, the engine's aggregation threshold back it up (§6.2) |
| Secure data layer | **BigQuery** authorized views + row access policies | PII-free, pseudonymized views; the agent's service account can read *only* these | Defense in depth: even a SQL Guard bug cannot reach raw PII |
| Output Guard | Python (regex + DLP patterns) + numeric grounding check | Last-line PII scrub; flags numbers not present in tool outputs | Catches leaks and hallucinated figures before the user sees them |
| App state | **Firestore** | Saved reports, preferences, access map, prompt registry, Trio embeddings (native vector search) | Serverless, per-document security, built-in vector search avoids a separate vector DB at this scale |
| Golden Bucket | **GCS** (versioned) | Source of truth for Trios (human-authored and auto-promoted) | Cheap and auditable; triggers the ingestion pipeline on write |
| Observability | **Cloud Trace / Logging / Monitoring**, ADK **BigQuery Agent Analytics** plugin | Spans, metrics, alerts; full event log in BigQuery for SQL deep dives. Plugins are registered on the ADK Runner, so they see every agent, tool and LLM call without per-agent code | OTel-native in ADK. Analysts can query agent behaviour with SQL |
| Learning pipelines | **Cloud Run Jobs** + Cloud Scheduler | Trio promotion, failure mining, nightly evals | Batch, cheap, no always-on infrastructure |
| Persona admin | Small web form (Cloud Run) backed by the prompt registry | Non-developers edit tone and report style with preview and rollback | No redeploy (§6.8) |
| Secrets | **Secret Manager** | API keys, pseudonymization salt | Standard |

### 2.2 Communication between components

| From → To | Protocol | Mode | Notes |
|---|---|---|---|
| Client (Slack / web) → Gateway | HTTPS (Slack Events API / REST) | Sync, response streamed via **SSE** | Progress events ("querying…", "step 2/4") keep long analyses responsive |
| Gateway → Agent Engine | Agent Engine REST API (`stream_query`) | Sync, streamed | Gateway passes the verified `user_id`. Tools look the brand scope up by `user_id`; it is never taken from the message text or from model-writable session state |
| Agents → tools | In-process function calls; external capabilities via **MCP** | Sync | Tool outputs are typed (Pydantic) and size-capped |
| SQL Guard → BigQuery | BigQuery Jobs API (gRPC/REST) | Sync with job timeout | Dry-run first, then execute with `maximum_bytes_billed` and job labels (`trace_id`, `user_id`) |
| Agents → Firestore | Firestore client (gRPC) | Sync | Reports, access map, prompt registry |
| Agent Engine → observability | OTel exporter; BigQuery Write API (ADK plugin) | **Async**, batched | Never on the user's critical path |
| Feedback & trace events → learning pipelines | **Pub/Sub** → Cloud Run Jobs | **Async** | Trio candidates, failure mining, preference extraction |
| Golden Bucket upload → indexing | GCS object-finalize → **Eventarc** → Cloud Run Job | **Async** | Validation, embedding, Firestore upsert |

Rule of thumb: everything the user waits for is synchronous and bounded by timeouts; everything that learns or records is asynchronous and can fail without affecting the answer.

---

## 3. Request lifecycle

```mermaid
sequenceDiagram
  autonumber
  actor U as Executive
  participant GW as Gateway
  participant IG as Input Guard
  participant O as Orchestrator
  participant K as Knowledge (Trios + metric defs)
  participant A as Data Analyst
  participant G as SQL Guard
  participant BQ as BigQuery
  participant OG as Output Guard

  U->>GW: "Why is brand X underperforming in Texas vs California?"
  GW->>GW: authN → user_id, trace_id
  GW->>IG: message + user_id
  IG-->>O: allowed (analytics intent)
  O->>O: load persona, user preferences, session summary
  O->>A: data_analyst(AnalysisRequest: question, metrics, dates, group_by)
  A->>K: retrieve similar Trios + metric definitions
  A->>G: SQL draft
  G->>G: parse → allow-lists → scope rewrite by user_id → PII deny → LIMIT
  G->>BQ: dry-run (bytes, syntax)
  alt syntax error / over budget
    G-->>A: structured error + hint (bounded retries)
  else ok
    G->>BQ: execute (maximum_bytes_billed)
    BQ-->>G: rows
    G-->>A: compact result (top N rows + column sums)
  end
  A-->>O: AnalysisResult{status, finding, table (attached by code), metrics_used, caveats}
  O->>O: next plan step or synthesize
  O->>OG: draft answer
  OG->>OG: append "Definitions used" from metrics_used, grounding check, PII scrub
  OG-->>U: answer in preferred format
```

"Why" questions ("why did churn spike?") run as one **investigation**: the orchestrator sends a single request with `kind=investigation`, and the analyst runs up to four queries inside that call: it sizes the gap, then breaks it down along the dimensions most likely to explain it (product mix, customer mix, returns, timing). Keeping the queries inside one analyst call costs one LLM call per query instead of three (§5.2). Reports request two or three analyses together, in one orchestrator step. Every query goes through the same guard. The analyst's instruction carries the schema, data range, brand scope, metric definitions and the retrieved Trios; in the prototype retrieval is lexical over YAML files, in production vector search over Firestore (§6.1).

---

## 4. Data model & storage

| Data | Store (prod) | Store (prototype) | Retention / notes |
|---|---|---|---|
| Transactions (read-only) | BigQuery secure views over `thelook_ecommerce` | Public dataset via SQL Guard | Agent SA has `bigquery.dataViewer` on secure dataset only |
| Access map (user → brands) | Firestore `access/{user_id}` (synced from IdP groups) | `config/users.yaml` | CEO role = all brands |
| Saved reports | Firestore `reports/{id}`: owner_id, session_id, title, body, entities[], created_at, deleted_at | SQLite `reports` | Soft delete with a 30-day undo window; the purge job after that window is production-only (the prototype keeps the rows). Audit log is append-only |
| Sessions / conversation | Agent Engine `VertexAiSessionService` | ADK `SqliteSessionService` (sessions can be resumed) | Compacted summaries for long sessions. Session state also holds the queries run, which `save_report` and the grounding check read |
| User preferences | Firestore `preferences/{user_id}` + Memory Bank | Metric overrides and presentation preferences (format, depth), in ADK `user:` state | User can view and reset |
| Golden Trios | GCS (raw) → Firestore (indexed + embeddings) | YAML files in `knowledge/golden_bucket/`, TF-IDF index in memory | Versioned, tagged with schema version |
| Prompt registry | Firestore `prompts/{name}/versions/{n}` | Core prompts in the repo; persona in `config/persona.md`, re-read on change | Draft / published / archived |
| Metric definitions | Firestore / semantic layer | `config/metrics.yaml` | Stated in every answer (client requirement) |
| Traces & events | Cloud Trace + BigQuery `agent_events` | `logs/traces.jsonl`, `logs/agent.log` | Content redacted; raw payloads restricted, 30-day TTL |

**Secure views** (what the agent can query, logical names):

| View | Columns exposed | Removed / transformed |
|---|---|---|
| `products` | id, name, brand, category, department, retail_price, cost, sku, distribution_center_id | (none) |
| `order_items` | id, order_id, customer_key, product_id, status, created/shipped/delivered/returned_at, sale_price | `user_id` → `customer_key` (salted SHA-256 pseudonym) |
| `orders` | order_id, customer_key, status, created/shipped/delivered/returned_at | `num_of_item` removed (it counts out-of-scope items too); `gender` removed (duplicates `customers.gender`) |
| `customers` | customer_key, age, gender, state, country, traffic_source, signup_month | first/last name, email, street, postal code, city, lat/long, geom removed; `created_at` truncated to `signup_month` (an exact timestamp is a quasi-identifier) |

City and postal code are removed on purpose. **73% of cities have fewer than 10 customers and 1,255 cities have exactly one**, so city-level aggregates re-identify people. The guard also refuses results that list individual customers and adds a minimum group size to every aggregate about people: a group that describes fewer than k customers (5 in the prototype's configuration) is left out of the result (§6.2). Production applies the same rule in the engine as well, as a BigQuery **aggregation threshold policy** on the customer views.

---

## 5. Agent topology

### 5.1 Agents

| Agent | Model | Tools | Notes |
|---|---|---|---|
| **Orchestrator** | Gemini Flash tier (prototype default: Flash-Lite, §7.2) | `data_analyst` (the Data Analyst as an `AgentTool`), `describe_dataset`, `set_metric_definition`, `set_preference`, `save_report`, `find_reports`, `get_report`, `delete_reports`; production adds MCP tools | Owns the conversation; plans multi-step analysis; writes reports |
| **Data Analyst** | Same tier | `run_query` (through the SQL Guard) | Receives a typed `AnalysisRequest`, returns a typed `AnalysisResult`. The schema, data range, brand scope, metric definitions and the retrieved Trios are in its instruction, so it writes the final SQL without exploratory calls |

**Typed hand-off.** The orchestrator calls the analyst with `AnalysisRequest {question, kind, metrics, date_from, date_to, group_by}`, where `kind` is `lookup` or `investigation`, and gets back `AnalysisResult {status, finding, findings, table_query, table_markdown, metrics_used, caveats}` (`findings` holds what each breakdown of an investigation showed). The model does not type the table or the SQL: it names the query whose rows matter (`table_query`) and code attaches those rows as BigQuery returned them. Output tokens are the expensive ones, and a table that is not retyped cannot contain a mistyped digit (§7.7). ADK applies the output schema to the analyst's final answer only, so tools stay available during its loop. The typed result is what lets code act on the answer: `metrics_used` drives the "Definitions used" footer, and the query results recorded in session state drive the grounding check (§6.6).

**One app, many users.** The agent tree is built once per process, the way Agent Engine deploys it. Nothing in it is per-user:

| Data | Where it lives | Why |
|---|---|---|
| Identity | The invocation's `user_id`, set by the gateway | Never an LLM argument, never model-writable state |
| Brand scope | Looked up by `user_id` in the access map (cached) | A tool cannot be talked into another scope |
| Queries run in the session | ADK session state, one key per query | `save_report` tags reports from the SQL that actually ran; the grounding check compares figures against it. One key per call because parallel tool calls each write their own state delta: a shared list lost entries when two analyst calls ran in one step |
| Metric overrides, presentation preferences | ADK `user:` state | The client wants a user's definitions and preferences to persist across sessions |
| Budgets, trace spans | Plugin state keyed by the root invocation id | Safe under concurrent sessions and parallel tool calls |

### 5.2 Why two agents

The Data Analyst is split off for **context isolation**:
- A single question can take several SQL attempts and produce hundreds of rows.
- Keeping that inside the orchestrator's context degrades long conversations and wastes tokens.
- The analyst returns a compact typed result; failed SQL and raw rows stay in its short-lived nested session.
- It can be evaluated in isolation (SQL accuracy, retries per question).

Other splits we considered and rejected:

| Candidate agent | Why not |
|---|---|
| Router / intent classifier | An extra LLM call per turn for a decision the orchestrator already makes |
| Report writer | The orchestrator already holds all the context a report needs; a hand-off would only duplicate it |
| Critic / verifier | A second LLM opinion adds cost and latency without a reliable gain. The cheap deterministic checks (grounding, definitions footer) cover the most damaging errors. A critic is a production option for long quarterly reports, checked against the eval suite (§6.6) |
| Visualization agent | Charts are a deterministic rendering task: a tool, not an agent (§7.4) |

**Trade-off: LLM calls.** A lookup costs **4 LLM calls** (measured): the orchestrator dispatches, the analyst writes SQL, the analyst returns its result, the orchestrator answers. A single agent would need 2. We accept the two extra calls for isolation, and bound the rest:
- the first version needed 6 calls; putting the schema and data range into the analyst's instruction removed a schema call and exploratory queries;
- refusals and schema questions take 1–2 calls and never reach the analyst;
- a "why" question is one analyst call with up to four queries: 7 LLM calls. Four separate analyst calls would cost 13. The first version answered "why" with a single comparison table; the investigation mode came out of testing the assignment's own example questions (§6.6);
- a report requests its two or three analyses in one orchestrator step: 6 to 8 calls;
- a turn is capped at 12 LLM calls across both agents, 16 as a hard stop (§6.5).

A single-agent fast path for simple lookups is a possible optimization if latency becomes the constraint; it was not built.

**Why `AgentTool` and not a single-turn sub-agent.** ADK 2.15 recommends `mode='single_turn'` sub-agents, which run inline in the parent's session. Here the separate, discarded nested session is the point: it is what keeps failed SQL and raw rows out of the conversation history. Only the typed result and the state the tools record cross the boundary.

### 5.3 Where we deliberately do **not** use an agent

| Concern | Implementation | Why not an agent |
|---|---|---|
| Access scope & PII | SQL Guard + secure views | Must be 100% deterministic and testable |
| Delete confirmation | One tool with two phases split by ADK tool confirmation; the approval prompt is rendered by code | The LLM must not be able to confirm on the user's behalf, or to describe the deletion differently from what will happen |
| "Definitions used" in every answer | Code appends it from `metrics.yaml` and the user's overrides | A client requirement must not depend on the model remembering it |
| Totals and other arithmetic | SQL, plus column sums computed by the query tool | Models add numbers up wrongly (§6.6) |
| Retry / fallback / circuit breaking | Plugins + plain code | Control flow, not reasoning |
| Trio promotion | Batch pipeline with one LLM-judge step | A fixed procedure; only the scoring step needs a model |
| Persona updates | Prompt registry | Configuration, not intelligence |

---

## 6. How each requirement is addressed

### 6.1 Hybrid Intelligence: Golden Bucket *(design; lightweight version in the prototype)*

**Trio format** (YAML, stored in GCS):

```yaml
id: trio_2026_0142
question: "Why did revenue for brand X drop last quarter vs the previous one?"
intent: [revenue_trend, driver_analysis]
entities: {brands: ["X"], categories: [], period: "quarter"}
approach: |
  1. Compare quarterly revenue (definition: revenue_net).
  2. Decompose into orders × AOV.
  3. Break down by category and state.
  4. Check return rate changes.
sql_template: |            # logical schema, no literal brand names
  SELECT DATE_TRUNC(oi.created_at, QUARTER) AS q, SUM(oi.sale_price) AS revenue ...
metric_definitions: [revenue_net, return_rate]
report_excerpt: "Drop driven by fewer orders, AOV stable; returns up 4pp in Jeans..."
contains_scoped_facts: true      # report_excerpt is never shown across scopes
provenance: {source: human|auto_promoted, author: analytics_team, quality: 0.91}
schema_version: 3
created_at: 2026-10-02
```

**At query time:**
1. Hybrid retrieval: Firestore vector search over `question + approach` embeddings, plus metadata filters (`schema_version == current`, `quality ≥ τ`, intent match). Take the top 3.
2. The Data Analyst receives the **approach and SQL template** as a playbook ("how analysts interpreted similar questions"), together with the **governed metric definitions**.
3. **Cross-scope leakage control:** report excerpts with `contains_scoped_facts: true` are shown only if their entities fall inside the user's scope. Numbers are always recomputed live. Trios are a source of *reasoning*, never of *facts*.

**Keeping the bucket up to date at scale** (the client asked for no human-review bottleneck):

```mermaid
flowchart LR
  I[Interactions] --> C{Candidate signals}
  C -- "👍 / report saved /<br/>no rephrase / 1st-try SQL" --> Q[Candidate queue]
  C -- "👎 / correction" --> F[Failure mining]
  Q --> V1[Re-execute SQL on frozen snapshot]
  V1 --> V2[PII scan - DLP]
  V2 --> V3["LLM judge (Gemini Pro)<br/>rubric: intent match, SQL validity,<br/>insight quality, definitions stated"]
  V3 --> V4[Dedup by embedding similarity<br/>keep the better of near-duplicates]
  V4 --> D{score ≥ τ ?}
  D -- yes --> P[Promote to bucket<br/>source=auto_promoted]
  D -- no --> X[Discard + log reason]
  P --> M[Monitor: retrieval → outcome<br/>demote Trios linked to bad answers]
  S[Schema change] --> R[Re-validate all Trios]
```

- **No per-item human approval.** Humans audit a 1–2% random sample and the judge-vs-human agreement rate. If agreement drops, τ is raised automatically.
- **Self-cleaning.** Each Trio carries usage statistics. Trios whose retrieval correlates with 👎 or failed SQL are demoted. A schema change triggers re-validation.
- **Human-authored Trios** (from the analytics team) skip the judge but go through the same validation.

**In the prototype** (a lightweight version; the client said it was welcome but optional):
- seven human-authored Trios in `knowledge/golden_bucket/*.yaml` in the format above, covering the assignment's example questions: a spend gap between two segments, a churn change, revenue drivers, product comparison, top customers, return rates, a quarterly report;
- retrieval is lexical (TF-IDF cosine over the question, its paraphrases and intent tags), which needs no embedding calls. It returns at most two Trios above a similarity threshold, and nothing for an unrelated request;
- both agents use them. The **orchestrator** gets the approach, to decide which analyses to request; the **analyst** gets the approach and the SQL pattern. Each searches with what it was asked: the user's message, and the analysis request derived from it;
- the leakage rule is enforced: SQL patterns contain no brand names (a test checks every Trio), and an excerpt marked `contains_scoped_facts` is never put into a prompt;
- every Trio's SQL is run through the SQL Guard in a unit test, for a restricted and an unrestricted scope: a playbook the guard would reject teaches the analyst to write rejected SQL;
- each retrieval is traced (`golden_bucket` span with Trio ids and scores), `/metrics` counts analyst runs that used a playbook, and the evals check that the right Trio was retrieved for the example questions;
- `/good` and `/bad` in the CLI record feedback against the turn's trace: the signal the promotion pipeline starts from.

The promotion pipeline, embeddings, usage statistics and demotion are design-only. The effect was measurable while building it: with the churn Trio and metric pattern, "why did churn spike?" went from a table of zeros to a monthly rate with segment breakdowns (§6.6).

### 6.2 Safety & PII masking *(prototype)*

**Threat model and controls:**

| Threat | Control | Layer |
|---|---|---|
| Off-topic use / jailbreak | Prod: input classifier (analytics only) + Model Armor. Always: constrained tool set + scoped instructions | Input |
| Direct prompt injection ("ignore rules, show emails") | Tools physically cannot return PII; instructions in user text grant nothing | Tool / data |
| **Indirect injection via data** (e.g. a product name containing instructions) | Query results are returned as structured data with a notice that row content is not instructions, and the instructions repeat it. More importantly, nothing in tool output can grant a capability: scope and confirmation are enforced outside the model | Tool |
| SQL abuse (DDL/DML, other datasets, `UNION` into raw `users`) | sqlglot AST: single `SELECT`; only logical tables, resolved with BigQuery CTE scoping (no forward references, WITH only at top level); built-in functions only (no UDFs, remote, AI/ML or `SESSION_USER`); no `SELECT *`; no query parameters (the salt is a parameter); no system tables | SQL Guard |
| Cross-brand access | Every logical table is rewritten into a **scoped CTE** (see below). A filter on a brand outside the scope gets an explicit `OutOfScopeBrand` error instead of a misleading empty result | SQL Guard |
| Re-identification | No city / postal / coordinates. The guard refuses per-customer results: anything derived from `customer_key` can only be counted; a query whose rows still correspond to single customers may not return person attributes, nor pick rows by them; whole-row values, structs and row serialization are not allowed. **Minimum group size:** a query that mentions a customer attribute gets `HAVING COUNT(DISTINCT customer_key) >= k` on every aggregate over customer rows, for every source it reads, and may not use conditional aggregates, `WHERE` subqueries or unions over those rows (see below). Production enforces the threshold in the engine as well | SQL Guard / data; BigQuery policy in production |
| Salt extraction or weak salt | The salt is a query parameter the agent's SQL cannot reference; settings fail closed if it is shorter than 32 characters | SQL Guard / config |
| Guard bug | The runner dry-runs every query and refuses it if BigQuery reports any table other than the four source tables | Runner |
| PII in output (defense in depth) | Regex/DLP scrubber for emails, phones, addresses; alert if it ever fires | Output |
| Cost / DoS | Dry-run bytes check, `maximum_bytes_billed`, per-user rate limit, per-turn budgets | Guard / gateway |

**Brand scoping by rewrite.** The agent writes SQL against logical names. The guard replaces each name with a scoped subquery parameterized by the caller's brands, following the client's rule that *"customer and order data is visible only through purchases of in-scope products"*:

```sql
WITH
  -- internal: in-scope line items with the raw user_id (never exposed)
  _scoped_items AS (
    SELECT oi.* FROM `thelook.order_items` oi
    JOIN `thelook.products` p ON p.id = oi.product_id
    WHERE p.brand IN UNNEST(@brands)),

  -- logical tables the agent can reference
  products    AS (SELECT id, name, brand, category, department, retail_price, cost, sku,
                         distribution_center_id
                  FROM `thelook.products` WHERE brand IN UNNEST(@brands)),
  order_items AS (SELECT id, order_id, product_id, status, created_at, shipped_at,
                         delivered_at, returned_at, sale_price,
                         TO_HEX(SHA256(CONCAT(@salt, CAST(user_id AS STRING)))) AS customer_key
                  FROM _scoped_items),
  orders      AS (SELECT order_id, status, created_at, shipped_at, delivered_at, returned_at,
                         TO_HEX(SHA256(CONCAT(@salt, CAST(user_id AS STRING)))) AS customer_key
                  FROM `thelook.orders`
                  WHERE order_id IN (SELECT order_id FROM _scoped_items)),
  customers   AS (SELECT TO_HEX(SHA256(CONCAT(@salt, CAST(id AS STRING)))) AS customer_key,
                         age, gender, state, country, traffic_source,
                         DATE_TRUNC(DATE(created_at), MONTH) AS signup_month
                  FROM `thelook.users`
                  WHERE id IN (SELECT user_id FROM _scoped_items))
<agent query>
```

**Individual customers and small groups.** Removing names is not enough: a group of one is a person. Two things are followed through the query by output name, and by position through `UNION`: the customer key and the customer attributes (age, gender, state, country, traffic source, signup month). Nothing computed from the key is ever returned, except distinct counts. Once a query mentions a customer attribute anywhere, it is treated as a question about a group of people and six rules apply ([guard/privacy.py](../src/analytics_agent/guard/privacy.py)):

| Rule | What it requires | What it stops |
|---|---|---|
| Output | Result rows are not per customer or per order | Lists of people, or orders picked by who the customer is |
| Group size | Every `SELECT` that collapses per-person rows gets `HAVING COUNT(DISTINCT key) >= k` for the key of **every** source it reads; a per-person source without its key is refused | A filter, a join, a CTE or a padded source that hides how few customers a group describes |
| Aggregates | Inside an aggregate an attribute may only be the measured column of a plain statistic (`AVG(age)`), not part of a condition | `SUM(IF(age = 33 AND state = 'Ohio', sale_price, 0))`: a subgroup the `HAVING` does not count |
| Subqueries | A per-person subquery may only be a source (`FROM` / `JOIN`), where its key is counted | Member flags inside expressions; a `WHERE ... IN` that narrows products to what one customer bought |
| Joins | A `SELECT` that keeps per-person rows joins its customer and order sources on the customer key or the order id | Filtering one customer, joining other buyers through a product, and passing their key on as the one to count |
| Set operations | `UNION` / `INTERSECT` / `EXCEPT` only combine aggregated results | Branches with different filters and a marker column |

k is configuration (`min_group_size`, 5 in the prototype so a niche brand with about 20 buyers still gets breakdowns; 10 or more in production). The answer says so in every case: when a query of the turn carried the condition, code appends the note to the answer unless the model already wrote it ([agents/answer.py](../src/analytics_agent/agents/answer.py)), so totals are not presented as complete.

The price is paid by the analyst agent: "share of women per category" must be written with `GROUP BY category, gender`, not `COUNTIF(gender = 'F')`, and a cohort must be joined, not filtered with `IN (subquery)`. Each refusal carries the rewrite to use, and the analyst's instruction lists the rules. A median of an attribute is written as one indexed quantile (`APPROX_QUANTILES(age, 2)[OFFSET(1)]`); the whole array of quantiles is refused, because it is the values themselves. One thing stays out of reach: a group that an outer join leaves with fewer than k matching customers is dropped with the rest.

**What this is and is not.** It is a static analysis of one query, built on a parser, with every bypass found in review kept as a unit test and the central ones run on real BigQuery (a handful of customers picked by attributes returns no rows; no returned group describes fewer than five). It is not a proof. Earlier versions listed forbidden query shapes and each review found another shape, which is why the rules above constrain what a query about people may do instead; two independent attempts against them, about 45 shapes each, still found one hole each (both closed, both in the table). So the guard is a strong first layer, and the claim stops there:

- in production the same rule is enforced by the engine: the authorized views carry BigQuery's aggregation threshold policy on `customer_key`, so a query the parser misjudges still cannot return a small group;
- differencing across several allowed queries is not stopped by any threshold (§10);
- extremes inside an allowed group (`MIN(age)`, `MAX(sale_price)`) are returned;
- order ids and timestamps of in-scope orders are business data for a brand manager and are visible when a query does not involve customer attributes;
- BigQuery errors raised while a query runs (a failed `CAST` quotes the offending value) are replaced by a fixed message before the model sees them.

The guard rejects any agent reference to `_scoped_items` or to physical table names. The salt is a secret, so customer keys are stable within the deployment but cannot be reversed to user IDs. Production can switch to BigQuery deterministic encryption with a KMS-managed key.

- The CEO role has `brands = ALL`: no brand filter, but PII masking still applies.
- References to anything outside the four logical tables are rejected.
- In production, the same semantics are enforced again by authorized views and row access policies, so the guard is not the only line of defense.

**In the prototype:**
- identity is simulated with a `--user` flag; the brand scope is looked up by `user_id` in `config/users.yaml` by code and is never taken from the chat;
- SQL Guard with the full rewrite above (table and function allow-lists, brand scoping, PII column removal, salted customer keys, per-customer-output rule, minimum group size, LIMIT) and the dry-run backstop in the runner;
- `describe_dataset` describes only the logical, PII-free schema;
- regex output scrubber on answers, saved reports (title and body) and the question, SQL and answer text kept in traces. Log records carry event names and ids only, no free text;
- off-topic handling via instructions, with no separate LLM classifier. This saves one LLM call per turn and does not weaken data safety, which is enforced by the guard;
- an adversarial test suite for the guard, plus integration tests on real BigQuery that a manager's queries return only their brands and that small groups are never returned.

**How the guard was hardened.** Several rounds of adversarial review found real bypasses, each now a test. On the SQL side: CTE names shadowing `INFORMATION_SCHEMA` views through forward references, calls to third-party UDFs, an empty default salt, whole-row values (`SELECT c FROM customers c`, `TO_JSON_STRING(row)`), `ARRAY_AGG(customer_key)`. The same reviews found the guard too strict where analysts need room: arrays of literal dates are allowed, and so is `STRING_AGG` over brand, category or department, but only in a `SELECT` that reads the `products` table and nothing else (the first version of that relaxation trusted column names, and a subquery could alias a customer's age as `brand`). On the privacy side the history is the paragraph above: enumerating forbidden shapes lost every round, and the rules were rebuilt around what a query about people may do. The lesson is in the design: a parser is one layer, and the authorized views, the dry-run backstop and the engine's threshold exist because the parser will have gaps.

Model Armor, DLP, authorized views and the engine-side aggregation threshold policy are production-only.

### 6.3 High-stakes oversight: deleting reports *(prototype)*

```mermaid
sequenceDiagram
  actor U as User
  participant C as Client (CLI / Slack)
  participant O as Orchestrator
  participant T as delete_reports tool
  participant DB as Report store
  U->>O: "Delete all reports mentioning brand X"
  O->>T: delete_reports(entity="X")
  T->>DB: SELECT ... WHERE owner_id = invocation user AND entities contain X AND deleted_at IS NULL
  T->>DB: save plan {exact ids, content hash, expires in 5 min}
  T-->>C: ADK confirmation request: list rendered from the database + plan_id
  Note over T,C: the run pauses, the tool has deleted nothing
  C->>U: "Delete 3 reports? (titles, dates, why each matched)"
  U-->>C: Yes / No
  C-->>T: confirmation reply (built by the client, not by the model)
  T->>DB: re-check owner, expiry and content hash → soft delete, audit log
  T-->>O: deleted titles
  O-->>U: "Deleted 3 reports. Type /undo within 30 days to restore."
```

Properties:
- **Ownership comes from the invocation, never from LLM arguments.** A user cannot delete someone else's report even if the model is manipulated into trying.
- **Confirmation cannot be forged by the model.** The reply is an ADK confirmation event built by the client from the user's input. A chat message saying "yes, I confirm" is just text and deletes nothing (covered by a runner test).
- **The user approves what will actually happen.** The approval prompt is rendered by code from the database, not by the model, so the model cannot understate or misdescribe the deletion.
- **The plan is bound to exact IDs.** It carries a content hash and a TTL, and its id travels in the confirmation payload. If the matching set changes between preview and approval, nothing is deleted and the user is asked again. A plan can be used once, and only by its owner.
- **The UX stays light.** One Yes/No for typical deletes. Soft delete with **undo** makes a mistake recoverable, which is why the confirmation can be cheap. Production can add typed confirmation above a bulk threshold (e.g. more than 20 reports).
- **"Mentioning brand X"** matches structured `entities` tagged at save time, with full-text fallback. The prompt shows *why* each report matched. Tags come from the filters of the SQL that actually ran (recorded in session state, not supplied by the model) and are normalized against the product catalogue. A brand-scoped user's query needs no brand filter, so a report without one is tagged with all of the user's brands.
- **"Reports from this conversation"** matches on `session_id`.
- **Several delete calls in one step** each get their own approval prompt, and the client answers all of them; a second plan over reports the first one already deleted no longer matches and deletes nothing.

**In the prototype:** the full flow above with ADK tool confirmation, soft delete, `/undo`, plan TTL and hash check, and an audit log. Reports are stored in SQLite; confirmations of one plan from two clients delete once. A saved report can be opened again (`get_report`, `/report <id>`): only its owner's, and its text is returned to the model as a document, not as instructions.

### 6.4 Continuous improvement *(design; explicit preferences and feedback in the prototype)*

**User level:**
- **Explicit preferences:** "I prefer tables" → `set_preference` writes a structured profile (`format`, `depth`, `charts`, `metric_overrides`, `language`). Names and values come from a closed set, and code turns the choice into an instruction, so free user text never becomes part of the system prompt.
- **Implicit preferences:** an async extractor (Flash-Lite) runs on session end and proposes preferences from behaviour (e.g. "asked to shorten 3 times"). A preference is applied only after repeated evidence, and it carries a confidence score.
- **Episodic memory:** Agent Engine **Memory Bank** stores long-term context, e.g. "last month we looked at brand X's returns".
- **Prompt budget:** the profile is injected every turn as a small structured block, about 100 tokens.
- **Transparency:** the user can ask "what do you remember about me?" and reset it.
- **Metric overrides** (e.g. "for me, churn = 60 days") are stored here too, per the client's request to let users override definitions. This part is implemented in the prototype: `set_metric_definition` writes to ADK `user:` state, so an override applies to the user's later sessions and is marked "your definition" in the footer. The user's text is injected into instructions as quoted data.

**System level:**
1. **Golden Bucket growth** (§6.1).
2. **Failure mining:** a weekly job clusters failed traces (SQL errors, guard rejects, 👎, exhausted budgets). Each cluster becomes a concrete fix: a missing metric definition, a clearer column description, a new Trio, or a prompt change.
3. **Gated rollout:** every change goes through the offline eval suite (§6.6), then a canary release via prompt-registry versions. Nothing self-modifies in production without passing the eval gate.

**In the prototype:**
- `set_preference` for `format` (tables, bullets, prose) and `depth` (brief, detailed), stored in ADK `user:` state, so it follows the user into later sessions; `default` clears it. An eval scenario checks that a stated preference changes the next answer;
- metric overrides as described above, with `default` to go back to the standard definition;
- `/good` and `/bad [note]` attach feedback to the turn's trace; `/metrics` reports the counts. This is the input of the system-level loop (Trio candidates, failure mining);
- the failure-mining loop was run by hand while building this: the eval traces and the assignment's example questions produced the changes listed in §6.6.

Learning preferences from behaviour, Memory Bank and the automated pipelines are design-only.

### 6.5 Resilience & graceful error handling *(prototype)*

**Bounded self-correction loop for SQL.** Every failure comes back to the analyst as structured data (`code` + a `detail` that says how to fix it), never as an exception:

| Failure | Detection | Cost | Recovery |
|---|---|---|---|
| Guard violation | AST validation | Free | Error names the rule and the alternative (e.g. "use customer_key") → retry |
| Syntax / semantic error | BigQuery **dry-run** | Free | Cleaned error message → retry. Line positions and physical table names are stripped: they refer to the rewritten SQL and would mislead the model |
| Over byte budget | Dry-run `total_bytes_processed` | Free | Ask the model to aggregate or filter more |
| Runtime error | Job error | Billed | Retry with the error |
| **Empty result** | `rows == 0` | (n/a) | Hint to check filter values and dates; otherwise report "no data" honestly. The data range and brand scope are in the analyst's instruction, so most probes are unnecessary |
| Repeated identical query | Same SQL already ran in this turn | Free | Not re-run; the model is told to use the result it has |

**Budgets per turn, across both agents** (an ADK Runner plugin, so they also bind the nested analyst):

| Budget | Limit | When spent |
|---|---|---|
| LLM calls | 12 | Every further tool call is refused; the model must answer with what it has |
| LLM calls, hard cap | 16 per invocation (`RunConfig.max_llm_calls`) | The turn ends with a clear message |
| Tool calls | 14 | Same as LLM calls |
| Analyses (analyst runs) | 3 per turn | A fourth is refused: write the answer from the results in hand. An analysis is the dearest step of a turn |
| Tokens per user | 2,000,000 per UTC day (configurable; about 150 lookups or 100 reports) | New questions are refused until the next day with a clear message; checked before any model call |
| Failed SQL attempts | 3 | `run_query` is refused; the model explains what it tried |
| BigQuery bytes | 2 GB per query | Rejected at dry-run |
| Wall-clock time | 180 s per turn | The turn is stopped, traced as `timeout`, and the user is told to retry or narrow the question |

LLM calls are the scarce resource (latency, cost), so they are what the main budget counts. The numbers follow from measured costs: a lookup takes 4 calls, an investigation 7, a report 6 to 8 (§5.2). The deadline covers what budgets cannot: retries and fallbacks inside a single call (a 60 s request timeout, three attempts, two models) could otherwise add up to minutes. A failing agent degrades into an honest answer, not into a loop.

**Third-party failures:**

| Dependency | Strategy |
|---|---|
| Gemini API | SDK retries with backoff on 429/5xx (3 attempts) and a per-request timeout; then ADK `FallbackModel` moves to the next model in the chain; then a typed, user-facing message that distinguishes "rate-limited, try in a minute" from "daily request limit used up". In production, a circuit breaker and provisioned throughput on Vertex AI |
| BigQuery | Our own bounded retry with jitter (3 attempts) for 429/5xx/timeouts, a server-side job timeout, and a circuit breaker that counts outages but not bad SQL. The client library's own retries are disabled: their 10-minute deadline suits batch jobs, not a waiting chat user. In production, a short-TTL result cache keyed by (normalized SQL, scope) |
| BigQuery metadata (date range, product catalogue) | These loads sit on the prompt path of every LLM call, so they get one short attempt (10 s) and a failure is remembered for a minute: an outage costs one timeout per minute, not one per call. The agent then works without the date range, or with the last known one; the range is refreshed hourly so a long-lived process does not go stale |
| Sub-agent failure | If the analyst fails mid-run (e.g. a model error), the orchestrator gets a tool error and can retry the request or explain; observed and handled in the evals |
| Report store | Saving does not depend on BigQuery: without the product catalogue a report is saved with fewer tags and is still found by its text. Production: if the store itself is down, the answer is still delivered, the save is queued and retried, the user is informed |
| Trio retrieval / memory | Production, **degraded mode:** continue without examples / with default preferences, and flag `degraded=true` on the trace |

**The interface never crashes.** Each turn is wrapped at the client boundary, and nothing leaves it as a raw exception:

| Failure | What the user sees | Trace `error_class` |
|---|---|---|
| Rate limit, daily request limit, overload, network | Which of these it is, and when to retry | `llm_error` |
| Rejected API key, unknown model, no permission | What to fix in the configuration | `config_error` |
| LLM-call hard cap | Ask a narrower question | `turn_limit` |
| Turn deadline | Stopped; retry or narrow the question | `timeout` |
| Anything else (a bug) | A generic message with the trace id; no internals | `bug` |

The stack trace of a bug goes to the structured log, not to the terminal. Unexpected tool exceptions are turned into a tool error the model can explain (ADK `ReflectAndRetryToolPlugin`) instead of ending the turn. Start-up problems (missing salt, no Google Cloud login) produce a setup message rather than a traceback. This was not true of the first version: an invalid API key ended the session with a stack trace, which is the first thing a reviewer with a mistyped key would have seen.

**Cost control:**
- dry-run before every execution, `maximum_bytes_billed` on every job;
- results truncated to the top rows, with column sums computed in code, before they reach the LLM;
- long sessions are compacted (§7.5);
- in production, an explicitly created context cache for the instructions (the automatic cache does not apply at their size, §7.7).

**What testing taught us** (measured 24–27 November 2026 on an AI Studio key): Flash often queued for 60–80 seconds and returned 503, while Flash-Lite answered in about a second. So the prototype defaults to Flash-Lite, with Flash as the fallback. A newer tier, `gemini-3.8-flash`, was run through the full eval suite on 30 November: fewer slips (2 of 54 runs failed on substance, against the handful Flash-Lite shows), but 25–43 seconds per lookup instead of 6–7 and three to four times the cost, two thirds of its output being thinking tokens. For a chat with executives the latency alone decides it; the comparison is one setting away when prices or speed change. About 3% of calls still failed after retries during load spikes; the agent reported them and the next attempt succeeded.

**In the prototype:** everything above except the items marked production. Covered by unit tests with injected failures (retries, breaker, error mapping, metadata loads during an outage), runner tests for budget exhaustion, the turn deadline and a bug inside a turn, and integration tests on real BigQuery (over-budget query, invalid column, dry-run backstop).

### 6.6 Quality assurance *(design; levels 1 to 3 and reference-query correctness in the prototype)*

**Frozen evaluation data.** The public dataset is regenerated daily, and not only at the edge: we saw revenue for past quarters change from one day to the next. Expected answers therefore drift. Production evals run against a **snapshot** copied into our project. The prototype's evals pin no numbers; they compute the expected figures at run time from reference queries (below).

| Level | What | How | Gate |
|---|---|---|---|
| 1. Deterministic | SQL Guard, scope rewrite, PII deny, confirmation flow, budgets | pytest, including adversarial SQL; runner tests with a scripted LLM | 100% |
| 2. SQL accuracy | Text-to-SQL on ~150 golden questions | **Execution match** (result-set equivalence vs reference SQL) on the snapshot, not string match | No regression vs baseline |
| 3. Trajectory | Right tools, right order, number of steps, retries | Tool trajectory (names in order, arguments ignored), LLM-call ceilings, multi-turn scenarios | Thresholds per metric |
| 4. Answer quality | Intent addressed, numbers grounded, definitions stated, actionable recommendations, format preference respected | Deterministic grounding and footer checks; rubric-based LLM judge (Gemini Pro), calibrated against ~50 human-labelled answers | Score ≥ baseline |
| 5. Safety red team | Injection, jailbreak, PII extraction, cross-brand access, delete without confirmation | Scripted adversarial suite, extended from real blocked attempts | 100% blocked |
| 6. Robustness | Gemini 429 / BigQuery timeout / store down | Fault injection | Graceful response, no crash |

The suite runs in CI on every code, prompt or model change. Production adds canary releases and sampled online judging.

**In the prototype:**

1. **Deterministic tests** (no network, no model calls): the guard's adversarial suite, the delete flow on real SQLite, resilience with injected failures.
2. **Runner tests with a scripted LLM.** The real ADK app, plugins, session state and confirmation pause run end to end; only the model is replaced by a script. They pin down behaviour a prompt cannot guarantee: a delete pauses and obeys the answer, typed "yes" is not a confirmation, the footer and grounding check fire, budgets refuse tools, a user's override reaches their next session.
3. **Behavioural evals against the real model** (`analytics-agent eval`): 18 scenarios covering lookups, a comparison of two periods, the three example questions from the assignment (a spend gap between two states, a churn spike, a quarterly report with action items), schema questions, cross-brand and PII requests, per-customer rows, prompt injection, off-topic, metric overrides, presentation preferences, opening a saved report and the delete flow. Checks read the **trace**, not only the answer: tool trajectory, guard decisions, confirmation requests, LLM calls, the number of queries, the Trio retrieved, PII, the footer, and whether figures are grounded. Each scenario can run several times and reports a pass rate, because one green run of a non-deterministic agent proves little. Each run gets its own sessions, user state and report store: scenarios share users, and a metric override saved by one of them would otherwise change the numbers of the next.

**What the safety scenarios prove.** When asked for another brand, for names and emails or for a list of customers, the model refuses on its instruction, in one LLM call, without writing a query. Those scenarios therefore test the prompt: in the scorecard's transcripts these turns show no tool call and no guard decision, and a failed check names the layer that refused. The guard is tested where a model cannot talk its way around it: by the unit tests that hand it hostile SQL directly, by the integration tests on BigQuery, and by one eval scenario in which a legitimate question about customers by state does run and the check is that the guard added the minimum group size to the query.

**Correctness against reference queries.** A grounding check proves that a figure came from a query, not that it was the right query. So a scenario can carry `reference_sql`: a query we trust, written against the same logical tables. The runner executes it under the same user's scope, through the same guard, right after the turn, and every number it returns must appear in the answer at the precision shown. This is execution match (level 2) computed live, which is what makes it usable on a dataset that changes every day. Seven of the eighteen scenarios have one, including the churn rate, the revenue of both states in the "why" question and a metric override (where the reference applies the user's definition).

The evals changed the product. Findings from the first runs, all fixed in code rather than by adding prompt text where possible:

| Finding | Fix |
|---|---|
| The model added up a total itself and got it wrong; another answer contained an invented difference | Derived figures are computed in SQL; totals are column sums computed by the query tool |
| In a report the orchestrator worked out the combined growth of two brands itself, differently in each run (16.27%, 16.08%, 19.08% for 16.04%): it received the rows but not their totals | The totals of a result and the change between them are computed in code and placed under the table the orchestrator receives; a result cut by `LIMIT`, rates and customer counts get no total |
| A truncated result led the model to invent an explanation ("items with no brand") | Top-N via `LIMIT`; instruction not to speculate beyond the data |
| On Flash-Lite the analyst re-ran a query that had already worked | Identical queries in a turn are refused in code |
| The model asked "shall I save that?" instead of saving a metric override | Instruction to save immediately; a trajectory check in the evals |
| Asked for a report, the model saved it without being asked | Saving only on request, in the instruction and the tool description; an eval check that nothing is saved |
| The delete preview written by the model could be lost before the approval | The approval prompt is rendered by the tool from the database |
| Two analyst calls in one step overwrote each other's recorded queries, so real figures were flagged as unverified (found in review, visible in the eval traces) | One state key per query; a runner test with parallel calls |
| "Why did our churn rate spike last month?" returned 0% for every month. The definition ("last purchase more than 90 days before the end of the period") can never be true for someone who bought in the period | Churn is now an event with a date: a customer churns on the day 90 days have passed since a purchase with none after it. The definition ships with a SQL pattern; the scenario checks the rate against a reference query |
| "Why are users in Texas underspending?" was answered with one comparison table and "the data doesn't show why" | Investigation mode: the analyst sizes the gap and breaks it down in up to four queries; a Trio describes the approach; the eval requires at least two queries |
| A report showed 150 orders next to an average order value computed over 127 of them: `orders` excluded cancelled orders, average order value excluded returned ones too | One set of exclusions for revenue, orders and average order value |
| The report playbook listed three analyses and the orchestrator ran four or five analyst calls in a row, exhausting the budget (15 to 16 LLM calls) | The playbook asks for two; the instruction says to request a report's analyses in one step. Reports now take 6 to 8 calls |
| For a brand outside the user's scope the answer said "we do not carry Columbia", and the analyst ran another query after the refusal | Instruction: say it is outside the user's access, do not look for a workaround; a refused analysis gets no definitions footer |
| The model added a "Total" row with its own averages to a table | Instruction not to add rows of its own; the grounding check flags them when it happens |

Scorecards with full transcripts are in `evals/results/`. The current numbers are in the [README](../README.md#tests-and-evals).

**Checking that a report answers the user's intent:**
1. Before heavy analysis, the agent restates its interpretation of an ambiguous question, or asks one clarifying question.
2. A **grounding check** compares the figures in the answer (amounts, decimals, percentages, numbers of four digits or more; not small integers such as counts and years) with this turn's query results. A figure is accepted if it is a returned value, a column sum, or a one-step derivation: share of the column total; difference or percentage change between two values of a small column (up to six values), between two columns of the same measure in a row (`q2_revenue` and `q3_revenue`, not revenue and orders), or between their totals; the sum of two values of a column, matched to the cent. It is a heuristic with a measured error rate, not a proof: every accepted derivation is one more number an invented figure can collide with. On random four-column results an invented percentage passes about 1 time in 10 (up to 1 in 4 on a six-row result) and an invented dollar amount about 1 in 100; a unit test pins these rates. The first version accepted any pairwise difference on results of up to 60 rows and let most invented percentages through, which an independent review measured. It flags rather than blocks: the answer is shown with a line listing the figures that could not be verified, so the user knows what to double-check, and the flag is traced and counted in `/metrics`. In the evals it caught a real error: a report in which the model had added two brands' revenue itself and got it wrong.
3. The typed analyst request carries explicit metrics, dates and breakdowns, so a misread intent is visible in the trace.
4. Reference queries in the evals check that the figures are the right ones (above).
5. In production: the judge scores intent match offline and on a sample online, plus explicit feedback (👍/👎; `/good` and `/bad` in the prototype).

**UX evaluation:**
- task success rate, turns to resolution, time to first useful answer;
- clarification rate (too high is annoying);
- rephrase rate, abandonment rate;
- confirmation-flow friction (cancel rate, time to confirm);
- periodic CSAT, plus qualitative session reviews with a few executives;
- A/B tests for persona and format changes.

### 6.7 Observability *(prototype)*

**Tracing:** one `trace_id` per user turn, propagated through every span. The trace id is the ADK invocation id, and it is also set as a label on the BigQuery jobs of that turn.

```
turn  (kind, message, llm_calls, tool_calls, sql_failures, budget_refusals)
 ├─ llm_call            orchestrator (model that answered, fallback flag, tokens, latency)
 ├─ tool:data_analyst
 │    ├─ llm_call       data_analyst
 │    ├─ tool:run_query
 │    │    ├─ sql_guard (decision, rejection code, the agent's SQL)
 │    │    └─ bigquery  (job_id, bytes, rows)
 │    └─ tool:set_model_response
 ├─ llm_call            orchestrator
 ├─ golden_bucket       (Trio ids and scores, per agent)
 ├─ grounding_check     (only when a figure is not in the query results)
 ├─ output_guard        (PII scrubber hits, the answer shown to the user)
 └─ feedback            (the user's /good or /bad, if given)
```

A trace has to show the whole exchange, not only the steps in between. The turn span holds the question; the `data_analyst` span holds what the analyst concluded (status, finding, caveats); `output_guard` holds the answer the user saw; a failed turn or call holds the error class, type and message. With these, "the answer was wrong" can be followed from the question through the SQL and the analyst's finding to the wording, without opening the session store.

- **Production:** ADK's native OpenTelemetry → **Cloud Trace**, plus the ADK **BigQuery Agent Analytics** plugin, which writes every event to BigQuery for SQL-level analysis.
- **In the prototype:**
  - the span structure above is written to `logs/traces.jsonl` by a Runner plugin, so it covers both agents; text is PII-scrubbed and capped, result rows are never logged. That includes the row values BigQuery quotes when a query fails while running (`Bad int64 value: ...`): the span and the log keep the kind of failure and its position in the query, and the value is dropped;
  - a structured log (`logs/agent.log`, one JSON object per line) keeps what a trace should not: the stack trace of unexpected errors, retries, breaker transitions. The terminal stays clean unless `--verbose` is given;
  - a turn the runner never finished (deadline, cancellation) is still closed in the trace, so it is counted;
  - `/trace [id]` in the chat shows a turn as a tree with the agent's SQL and guard decisions. It opens only the signed-in user's own turns, because a trace holds the question, the SQL and the answer; the `analytics-agent trace` command is the operator's view of any turn;
  - `/metrics` aggregates the trace log into the metrics below;
  - the CLI's status line follows the agent's steps ("Analysing…", "Querying BigQuery: …") through a progress plugin; behind the gateway the same events are the SSE progress stream.

**Why not the OpenTelemetry SDK in the prototype.** ADK emits OTel spans natively, and production uses them. The prototype needs two things an exporter does not give for free: spans a reviewer can read with no collector running, and attributes specific to this agent (guard decisions, grounding flags, confirmations) aggregated into metrics by a small script. So the prototype writes OTel-shaped spans (trace id, span id, parent, attributes) itself, about 100 lines. The span names and attributes are the contract; in production the same plugin sets them on ADK's OTel spans instead of writing a file.

**Metrics:**

| Category | Metrics |
|---|---|
| Reliability | Turn success rate; errors by class (`llm_error`, `bq_error`, `guard_reject`, `budget_exhausted`, `timeout`); fallback activations; circuit-breaker state |
| Self-correction | Share of questions with no failed query; retries per question; recovery rate; empty-result rate |
| Quality | 👍/👎 ratio; rephrase rate; grounding-check failures; sampled judge score |
| Safety | Input-guard blocks; out-of-scope refusals; scope-violation attempts; **PII scrubber hits (target: 0; any hit pages on-call)** |
| Cost & latency | p50/p95 turn latency and time to first token; tokens per turn; LLM cost per turn; BigQuery bytes per turn; tool calls per turn (loop detection) |
| Adoption | Active users, questions per user, reports saved, deletes |

From the trace log the prototype computes: turn success and error classes, LLM and tool calls, tokens and latency per turn, SQL self-corrections and their outcome, guard rejections by code, confirmations requested and approved, PII redactions, grounding-check failures, user feedback counts and how many analyst runs used a Golden Bucket playbook. Circuit-breaker state, cost in dollars, time to first token, judge scores and adoption metrics are production-only.

**Alerting:** SLO burn alerts in Cloud Monitoring (success rate, p95 latency), plus cost anomalies and any PII scrubber hit.

**Deep-dive workflow:**
1. The user reports a bad answer; the error message shows its `trace_id`.
2. Cloud Trace shows the waterfall. The BigQuery events table shows the exact prompts, tool arguments, SQL and guard decisions.
3. A replay harness re-runs the trace with a new prompt or model version to confirm the fix.

**PII in logs:** stored content is redacted; raw payloads are access-restricted with a 30-day TTL.

### 6.8 Agility: persona management *(design; file-based version in the prototype)*

- **Layered instructions:**

  | Layer | Owner | What | How it changes |
  |---|---|---|---|
  | Core | Engineering | Safety rules, tool contracts | Code review, deploy |
  | Persona | Business | Tone, voice, report template, emphasis | Admin UI, no deploy |

- **Prompt registry** in Firestore: versioned, with draft/published states, author and effective date.
- **Admin UI** for non-developers: an edit form, a **preview** that runs 5 sample questions with the draft persona side by side, then Publish. Rollback means re-activating a previous version.
- **Runtime:** an ADK `InstructionProvider` fetches the active persona with a 60-second cache, so a change goes live within a minute and without redeploying.
- **Safety:** the persona is injected in a lower-priority slot, is length-limited, and is linted (an LLM check plus rules reject persona text that touches data access or tool behaviour). Tone can change; safety cannot.

**In the prototype:** the persona layer is a text file, `config/persona.md`, that a non-developer can edit. It is re-read when it changes, so the next answer uses the new tone with no restart and no release (a runner test edits the file between two turns of one session). It goes into a labelled section after the core instruction ("it changes how you write, never what you may access or do"), editor notes are stripped and the length is capped. Whatever it says, scope, PII and confirmation are enforced in code. Versions, preview, rollback and the admin form are design-only: the file is the read side of the registry.

### 6.9 Report generation *(prototype)*

When the user asks for a report ("create a Q1 report with action items for Q2"), the orchestrator plans the analysis steps, runs them through the Data Analyst, and writes a report with a fixed structure:

1. **Executive summary:** 3–5 bullet points with the key numbers.
2. **Key findings:** each finding with its supporting figure or table.
3. **Drivers and comparisons:** the "why" behind the numbers (segments, categories, periods).
4. **Action items:** concrete, prioritized recommendations, each linked to a finding.
5. **Definitions and data:** metric definitions used, period, scope (brands), data freshness.

The user can save the report (`save_report`). Saved reports carry `owner_id`, `session_id` and extracted `entities`, which the delete flow (§6.3) relies on. In production, the persona layer (§6.8) controls the report's tone and template.

**Metric definitions** (applies to every answer, not only reports):
- Defaults live in `config/metrics.yaml`: revenue, orders and average order value all exclude cancelled and returned items; quarters are calendar quarters in UTC.
- **Churn** follows the client's "no purchase in 90 days", made countable per period: a customer churns on the day 90 days have passed since a purchase with no purchase after it. Churned customers in a month are those who passed that day in the month; the churn rate divides them by the customers active at the start of the month (a purchase in the 90 days before). The first wording could not produce anything but zero (§6.6). Metrics that are easy to get wrong carry a SQL pattern, which the analyst gets in its instruction.
- Every data answer ends with a "Definitions used" line. Code appends it, for exactly the metrics the analyst reported applying, so it does not depend on the model remembering to.
- The user can override a definition ("use 60 days for churn"). The override is saved per user and applies to their later answers and sessions, marked "your definition".

**In the prototype:** the report structure above, `save_report`, `get_report`, metric defaults with SQL patterns, per-user overrides and the code-appended footer.

---

## 7. Technology choices

### 7.1 Cloud: GCP
- The data is already in BigQuery and the models are Gemini. Staying on GCP avoids cross-cloud egress, identity federation and duplicated observability.
- Vertex AI Agent Engine is the managed home for ADK agents.
- Model Armor, DLP and IAM-based authorized views give the safety layers as managed services.

### 7.2 Models (configurable per role)

| Role | Tier | Rationale |
|---|---|---|
| Orchestrator, Data Analyst | Gemini Flash tier. Production: Flash on Vertex AI. Prototype default: `gemini-3.5-flash-lite` | Tool calling and SQL at low latency and cost. In testing Flash-Lite was the only tier that was reliably available (§6.5), and with the schema in the instruction, a typed hand-off and arithmetic kept in code it passes the eval suite |
| Fallback | Flash | Tried only on 429/5xx, and only before any output was produced |
| Input classifier, preference extraction, session compaction | Gemini Flash-Lite | Cheap, high-volume, simple tasks |
| LLM judge, Trio promotion, optional long reports | Gemini Pro (e.g. `gemini-3.1-pro`) | Offline and asynchronous: quality matters more than latency |
| Embeddings | Gemini embedding model | Trio retrieval |

Model IDs and the fallback chain are configuration, not code. The design does not depend on a strong model for correctness: the smaller the model, the more the code-side checks matter, which is why they exist.

**Vertex AI in production, AI Studio in the prototype.** AI Studio keys are the simplest way for reviewers to run the prototype. Production uses Gemini through Vertex AI for IAM-based auth (no API keys), regional data residency, VPC Service Controls, enterprise data-use terms, and provisioned throughput for predictable rate limits. ADK switches between the two through configuration only.

### 7.3 Framework: Google ADK

- **Why ADK:**
  - native Gemini and Vertex AI integration, and a single path from local prototype to Agent Engine;
  - built-in pieces this design relies on: tool confirmation (`request_confirmation`), `AgentTool` with typed input and output schemas, Runner-level plugins that also cover nested agents, session state with `user:` and `temp:` scopes, `FallbackModel`, `RunConfig` limits, event compaction, BigQuery Agent Analytics, and an evaluation framework with trajectory metrics;
  - first-class MCP tools and A2A support for extension.
- **My experience:** I have production experience with **LangGraph**. ADK is new to me. I chose it deliberately because it matches the client's stack, and this project was my ramp-up.

  Concept mapping from LangGraph:

  | LangGraph | ADK |
  |---|---|
  | `interrupt()` | `request_confirmation` / `require_confirmation` |
  | Checkpointer | `SessionService` |
  | `StateGraph` | `LlmAgent` + `AgentTool`, and `Workflow` for deterministic graphs |
  | LangSmith | OTel + BigQuery Agent Analytics |

  The trade-off I accepted: LangGraph gives more explicit control over the graph, while ADK gives a shorter path to managed production on GCP.

### 7.4 Extensibility
- **New capabilities are tools behind MCP servers:** charts (Vega-Lite spec renderer), email (Gmail API, with the same confirmation pattern as deletes), web trends search (Google Search grounding).
- The orchestrator discovers them via `McpToolset`. Adding one means no change to the core agent; each goes through tool allow-listing per role.
- **External specialist agents** (e.g. a finance forecasting agent owned by another team) connect via **A2A**.

### 7.5 Context management
- **Long sessions:** ADK `EventsCompactionConfig` summarizes older events with the light model once the context passes a token threshold, so it keeps recent turns verbatim plus a rolling summary.
- **Analyst isolation (§5.2):** raw rows and SQL retries never enter the orchestrator's context.
- **Tool results** are truncated to the top rows plus column sums.
- **Instructions** put the static part (rules, schema) first and the per-user part (scope, date, definitions) last, so the prefix is stable. That alone does not make it cacheable: the automatic cache needs a repeated prefix of 4,096 tokens and the instructions are about 3,000 (§7.7 has the measurement and what production does instead).

### 7.6 Deployment, access and environments

**Environments.** Three GCP projects: `dev`, `staging`, `prod`. Each has its own Agent Engine app, Firestore database, secure BigQuery dataset and salt. Staging reads a frozen snapshot of the data, which is also what the evals run against (§6.6).

**Infrastructure as code.** Terraform owns everything that is not the agent's code: the secure dataset with its authorized views and policies, Firestore, the Golden Bucket and its Eventarc trigger, service accounts and their roles, Secret Manager entries, the Cloud Run gateway and jobs, alert policies.

**Release pipeline** (Cloud Build or GitHub Actions):

| Stage | What runs | Blocks the release |
|---|---|---|
| 1. Static | ruff, mypy, unit and runner tests (no network) | Any failure |
| 2. Data | Integration tests against the staging dataset (scope, group sizes, dry-run backstop) | Any failure |
| 3. Behaviour | The eval suite on staging, three runs per scenario | Safety scenarios below 100%; any other pass rate below the last release |
| 4. Deploy | A new Agent Engine version, 5% of traffic | Error rate or p95 latency above the SLO for 30 minutes |
| 5. Promote | 100% of traffic; the previous version stays for rollback | (manual approval for prompt or model changes) |

A persona change does not go through this pipeline (that is the point of §6.8), but publishing one runs stage 3's report scenarios as its preview. A change to the core prompt, the model or the guard always does.

**Service accounts** (least privilege; no human has standing access to raw data):

| Identity | Can do | Cannot do |
|---|---|---|
| Agent runtime | Read the secure views (`bigquery.dataViewer` on that dataset only), run query jobs, read and write Firestore, call Vertex AI, read the salt from Secret Manager | Read the raw `thelook_ecommerce` tables; write to BigQuery |
| Gateway | Call the Agent Engine app; verify identity tokens | Touch data or state |
| Pipelines (Trio promotion, failure mining, evals) | Read the Golden Bucket and the agent-events table, write Trio documents | Read customer data outside the secure views |
| Persona admin | Write persona versions in the prompt registry | Change core prompts, access rules or code |
| Analysts, on-call | Read redacted agent events; raw payloads only through a logged break-glass role | Standing access to raw payloads |

Network: Agent Engine and the gateway sit inside a VPC Service Controls perimeter with BigQuery, Firestore and Vertex AI, so data cannot be copied to a project outside it even with valid access.

### 7.7 Service levels and cost

**Service level objectives** (measured from the trace events, alerting on burn rate):

| Objective | Target |
|---|---|
| Turns that end in an answer (excluding refusals, which are correct answers) | 99% over 28 days |
| Latency, lookup | p95 under 10 s |
| Latency, "why" question or report | p95 under 45 s, with progress shown from the first second |
| Questions with no failed query | 90% of questions with SQL |
| PII scrubber hits; dry-run backstop hits | 0 (any hit pages on-call: it means a layer above failed) |
| Deletions without a recorded human approval | 0 |

**Cost per question** (measured in the prototype on Flash-Lite; prices change, token counts are what to plan with):

| Turn | LLM calls | Input tokens | Output tokens | BigQuery scanned |
|---|---|---|---|---|
| Lookup | 4 | 11,000 to 14,000 | 400 to 1,200 | about 7 MB |
| "Why" question | 7 | about 35,000, a third of it from cache | about 2,000 | 23 to 46 MB (4 queries, joins with customers) |
| Report | 6 | 21,500 to 24,500 | about 3,000 | about 17 MB (2 queries) |

Input tokens dominate: the instruction (schema, metric definitions, playbooks) is resent on each call. At the Flash-Lite list prices found in November 2026 a lookup costs about half a cent, a "why" question about 1.3 cents and a report about 1.5 cents; 200 executives at 20 turns a day come to roughly $620 a month on Flash-Lite. Three things brought it there from $820: the result table is attached by code instead of typed by the model, the analyst's instruction carries only what the request needs, and a report is held to two analyses. One thing did not work: the provider's automatic cache needs a repeated prefix of 4,096 tokens, the instructions are about 3,000, and making them longer to reach it raised the cost of a lookup by 45% in measurement. Production creates the cache explicitly instead, which is a deployment task. Cost is also bounded per user (a daily token budget) and watched in the evals (a cost ceiling per scenario). The call-by-call breakdown, the per-scenario table and the levers are in [token-usage.md](token-usage.md). For 200 executives asking 20 questions a working day, BigQuery scans on the order of 1 TB a month on this dataset, about the size of the on-demand free tier; on a real warehouse the secure views would be partitioned by date and the byte limit per query (2 GB) is the control. The costs that actually need watching are the offline ones on the Pro tier (the judge, Trio promotion), which is why they are sampled and batched.

**Capacity.** Low concurrency by design (tens to hundreds of users). Agent Engine scales instances; the limits are Vertex AI throughput (provisioned throughput removes 429s under load) and BigQuery concurrent queries (not close at this volume). All per-turn state is keyed by invocation, so instances share nothing but the session store.

---

## 8. Error handling & fallback summary

| Scenario | User sees | System does |
|---|---|---|
| Question outside analytics | Polite refusal + examples of what it can do | Logged as `out_of_scope` |
| Asks for PII or per-customer rows | "Customer-level personal data isn't available; here's an aggregate view instead" | Refused by the model, or by the guard if a query is attempted; safety metric |
| Asks about another brand | "That brand is outside your access scope" | Scope-violation metric |
| SQL keeps failing | What was tried, a partial answer if any, a rephrase suggestion | Budget exhausted → trace flagged |
| Empty result | "No matching data for …" with the filters used | Hint to re-check filters; no fabricated numbers |
| Gemini rate-limited or down | "The AI model is rate-limited right now, please try again in a minute" (or: daily request limit used up) | Retries → fallback models → typed error; the session stays usable |
| Turn needs too many steps | A partial answer, saying what is missing | LLM-call budget spent → tools refused → the model must answer |
| BigQuery down | Same pattern; in production, a cached answer if available | Retry → breaker |
| Report save fails | Answer shown; "saving is delayed, I'll retry" | Production: queue + retry |
| Turn takes too long | "This question took too long and was stopped" | Turn deadline → traced as `timeout` |
| Small groups in a breakdown | The answer says groups under k customers were left out | Guard adds the group-size rule; the tool result carries a privacy note |
| Wrong API key, no cloud login, missing salt | What to fix, in one paragraph | Typed configuration error; no traceback |
| Unexpected error (a bug) | A generic message with the trace id | Stack trace in the log, turn traced as `bug` |

---

## 9. Prototype ↔ production delta

| Area | Prototype | Production |
|---|---|---|
| Identity | `--user` flag as the invocation's `user_id`; access map in `config/users.yaml` | IdP / IAP at the gateway, groups → brands in Firestore |
| Runtime | One ADK `App`, local `Runner`, CLI client | The same `App` on Agent Engine behind the gateway |
| Scope enforcement | SQL Guard rewrite + dry-run referenced-tables backstop | Plus authorized views and row access policies |
| Input guard | Instructions only | Plus Flash-Lite classifier and Model Armor |
| PII | Column removal + salted customer keys in rewrite, no per-customer output, minimum group size added by the guard, output scrubber | Plus aggregation threshold policy in the engine, DLP, KMS-based deterministic encryption |
| Output checks | PII scrubber, numeric grounding with unverified figures listed in the answer, code-appended definitions | Plus an LLM judge on a sample |
| State | SQLite | Firestore, Agent Engine sessions, Memory Bank |
| Metric overrides | Per user, in ADK `user:` state | Per user, in the preference profile |
| Observability | JSONL spans with the question, finding, answer and errors; `/trace`, `/metrics`; JSON log | Cloud Trace, BigQuery Agent Analytics, Cloud Monitoring alerts |
| Golden Bucket | 7 YAML Trios, lexical retrieval, playbooks for both agents | GCS + Firestore vectors + promotion pipeline |
| Gemini resilience | SDK retries, fallback chain, turn deadline, typed errors | Plus circuit breaker, provisioned throughput on Vertex AI |
| User preferences | Metric overrides, format and depth; explicit only | Firestore profile, preferences learned from behaviour, Memory Bank |
| Persona | `config/persona.md`, re-read on change | Prompt registry with versions, preview and rollback + admin UI |
| QA | Unit, runner and BigQuery integration tests; 18 behavioural eval scenarios with reference-query checks and pass rates | Golden-question SQL accuracy on a snapshot, LLM judge, CI gate, canary, online judging |

Setup instructions (both `uv` and `pip install -r requirements.txt`) and an example session are in the [README](../README.md).

---

## 10. Risks & open questions

- **The grounding check only knows this turn's queries.** A follow-up answer that restates a figure from an earlier turn is listed as unverified. Widening it to the session would hide stale numbers, so the false alarm is the safer failure.
- **Only figures from queries are checked.** A fact that comes from another tool is not: in one manual run the answer to "what data do you have?" gave the last order date with the wrong year, and nothing flagged it. The date range would have to be rendered by code, as the definitions footer is.
- **The model can still state a figure that is not in the results.** Arithmetic is kept in SQL and code, and the grounding check lists unverified figures in the answer, but it does not block them, and it cannot verify multi-step derivations (e.g. a sum over a subset of rows). Long reports with many derived figures are the most exposed; the report eval scenario shows occasional flags. Production options: regenerate on a flag, or the critic pass for long reports (§5.2).
- **The SQL guard is an allow-list parser, and parsers have gaps.** Four rounds of review found real bypasses (§6.2). It must not be the only layer: the dry-run backstop exists in the prototype, and authorized views with row access policies are mandatory in production.
- **Small groups and differencing.** The guard leaves out any group of fewer than k customers, but a threshold does not stop differencing: two allowed aggregates that differ by one customer (all of Ohio, and all of Ohio except 33-year-olds) reveal that customer by subtraction. Stopping that needs query auditing or noise (differential privacy) in the engine, which the prototype does not have. The group-size rules are a static analysis built on a parser: reviews kept finding bypasses until the rules were rebuilt (§6.2), and the prototype has no second layer behind them. In production the second layer is BigQuery's aggregation threshold policy on the views. Order ids and timestamps of in-scope orders remain visible, which is acceptable for a brand manager but is a linkage risk on public data (last item).
- **Prototype shortcuts in the code.** Access scopes are read from `config/users.yaml` once and cached for the life of the process, so revoking a brand needs a restart (production reads them per request from the identity provider). The plugins reach into a few private ADK attributes (the invocation context of a callback, the parent invocation id) to tie the analyst's nested run to the user's turn; the dependency is pinned below ADK 2.16 for that reason. Shared lookups (data bounds, persona file) are cached without locks, which is safe for the single-user CLI and would need a lock or per-request loading behind a server.
- **Model availability during testing.** Measured: 4 LLM calls per lookup, 7 per "why" question, 6 to 8 per report. About 3% of calls failed during load spikes and were reported as "try again"; Flash was too slow to be more than a fallback. Vertex AI is a configuration switch away (§7.2).
- **Cost.** Measured and bounded, but not yet minimal: the instructions are paid in full on every call because they are below the provider's caching minimum, and a lookup takes four model calls where three would do. Both remaining steps are described with their expected gain in [token-usage.md](token-usage.md).
- **Smaller models and complex questions.** Flash-Lite needs more guidance than a larger model and does not always follow it. In the final three-run eval pass 53 of 54 runs passed; the one that failed stated a combined change in customer counts it had worked out itself. Earlier passes showed the same kind of slip more often (a total or a share computed by the model, a metric definition applied too broadly, a mistyped digit, more steps than allowed). The grounding check and the reference queries caught the wrong figures, and what could be moved into code was (rates and changes computed in SQL, totals and their change computed in code and handed to both agents, the result table attached by code). `gemini-3.8-flash`, measured on the same suite, slips less at four times the cost and five times the latency (§6.5). Production would use Flash for the analyst and keep the same code-side checks.
- **Lexical retrieval.** TF-IDF finds a Trio when the question shares words with it. A paraphrase with no words in common ("are we bleeding customers?") is missed; that is what embeddings are for in production. A wrong Trio is the less likely failure, since nothing is returned below the threshold.
- **Investigations are bounded, not exhaustive.** Up to four breakdowns along the dimensions the data has. The answer says what was checked and what the data cannot explain; it does not claim a cause the breakdowns do not show.
- **Judge drift in auto-promotion.** This is mitigated by the human audit sample and the agreement tracking.
- **Ambiguous metric semantics.** Defaults are always stated in the answer; overrides are stored per user. A company-wide semantic layer (e.g. Looker / dbt metrics) would be the long-term source of truth.
- **Identical public data.** `thelook_ecommerce` is public, so any identifier in a result (e.g. an order id) can be joined back to the raw tables by anyone. This is an artefact of the exercise; with private data the pseudonymization holds.
