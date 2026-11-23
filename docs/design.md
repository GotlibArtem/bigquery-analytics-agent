# Retail Data Analysis Agent: High-Level Design

> **Status:** draft v0.1 · **Author:** Artem Gotlib · **Client:** OpsFleet
> Clarifications agreed with the client are in [client-clarifications.md](client-clarifications.md).

## 0. TL;DR

A conversational analytics agent for non-technical executives, built on **GCP** with **Google ADK + Gemini**, querying **BigQuery**.

The design rests on one principle: **the LLM reasons, deterministic code enforces.**
- **The LLM** interprets questions, plans multi-step analysis and writes the narrative.
- **Code** enforces everything that must never go wrong: brand-level access scope, PII masking, SQL safety, cost limits, and the delete-confirmation flow.

The prompt is never a security boundary.

| | Production design | Prototype (this repo) |
|---|---|---|
| Interface | Slack / web via Cloud Run gateway | CLI (Typer + Rich) |
| Agent runtime | Vertex AI Agent Engine (ADK) | ADK `Runner`, local process |
| LLM | Gemini on Vertex AI (Flash / Flash-Lite / Pro tiers) | Gemini via AI Studio key |
| Data | BigQuery authorized views + row access policies | BigQuery public dataset + SQL guard rewrite |
| App state | Firestore (reports, preferences, prompt registry, Trio vectors) | SQLite |
| Golden Bucket | GCS + Firestore vector search + promotion pipeline | *Optional:* local YAML Trios + simple retrieval |
| Observability | OpenTelemetry → Cloud Trace, ADK BigQuery Agent Analytics, Cloud Monitoring | OTel-style spans → JSONL + `/trace` and `/metrics` CLI commands |

The prototype implements **Safety & PII, High-Stakes Oversight, Resilience and Observability** (as agreed with the client), plus the core chat and report capabilities. User preferences (§6.4), QA pipelines (§6.6) and persona management (§6.8) are design-only. Each requirement section below ends with an explicit **In the prototype** line.

### Key assumptions

Confirmed with the client (see [client-clarifications.md](client-clarifications.md)):
- Access is scoped by **brand**: each manager owns one or more brands, and the CEO sees everything. Customer and order data are visible only through purchases of in-scope products.
- Metric defaults: revenue excludes cancelled and returned items; churn means no purchase in 90 days; quarters are calendar quarters in UTC. The definition used is stated in every answer, and users can override it.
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
4. **Every loop has a budget.** Self-correction, tool calls, tokens and BigQuery bytes are all capped per turn. A failing agent degrades into an honest answer, not into an infinite loop or a surprise bill.
5. **One core, many adapters.** The agent core is a library. CLI, Slack and web are thin adapters, and new capabilities are new tools (MCP), not new agents.
6. **Everything is traceable.** Every turn has a `trace_id` that reconstructs the full message, tool-call and SQL history.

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
    GW["API Gateway<br/>FastAPI<br/>authN · rate limit · scope resolution"]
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
| API Gateway | **Cloud Run** (FastAPI) | AuthN (Google Workspace OIDC / IAP), resolve the principal to an `AccessScope` (brands), per-user rate limits, streaming to clients | Stateless, scales to zero, easy Slack/web adapters. Keeps auth out of the agent runtime |
| Agent runtime | **Vertex AI Agent Engine** running ADK | Hosts the agents; managed sessions, Memory Bank, autoscaling | Native ADK target, no infrastructure for session state, built-in tracing |
| Input Guard | **Model Armor** + Flash-Lite classifier | Prompt-injection and jailbreak screening; "is this an analytics question?" | Managed GCP service for prompt screening. The cheap classifier handles domain scoping |
| Orchestrator Agent | ADK `LlmAgent`, Gemini Flash | Conversation, intent clarification, planning, reports, preference handling | The only component that needs open-ended reasoning across turns |
| Data Analyst Agent | ADK `LlmAgent` wrapped as `AgentTool` | Text-to-SQL, self-correction, returns a compact structured result | Context isolation: schemas, SQL retries and raw rows stay out of the main conversation (§5.2) |
| SQL Guard | Python + **sqlglot** | Parse, allow-list, scope rewrite, PII deny, LIMIT injection, dry-run cost check | Deterministic AST-level enforcement. Testable at 100% |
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
| Gateway → Agent Engine | Agent Engine REST API (`stream_query`) | Sync, streamed | Gateway passes `user_id`, `AccessScope` and `trace_id` in session state; the agent never derives identity from the message text |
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
  GW->>GW: authN → AccessScope{brands:[X,Y]}, trace_id
  GW->>IG: message + scope
  IG-->>O: allowed (analytics intent)
  O->>O: load persona, user preferences, session summary
  O->>A: analyze(question, plan step 1)
  A->>K: retrieve similar Trios + metric definitions
  A->>G: SQL draft
  G->>G: parse → allow-list → scope rewrite → PII deny → LIMIT
  G->>BQ: dry-run (bytes, syntax)
  alt syntax error / over budget
    G-->>A: structured error + hint (bounded retries)
  else ok
    G->>BQ: execute (maximum_bytes_billed)
    BQ-->>G: rows
    G-->>A: compact result (summary stats + top N rows)
  end
  A-->>O: {finding, table, sql, definitions_used}
  O->>O: next plan step or synthesize
  O->>OG: draft answer
  OG->>OG: PII scrub + numeric grounding check
  OG-->>U: answer in preferred format + "Definitions used" footnote
```

Multi-step questions ("why did churn spike?") run as several `analyze` calls: metric trend → segment breakdown → driver analysis → comparison. The orchestrator plans them, and every step goes through the same guard.

---

## 4. Data model & storage

| Data | Store (prod) | Store (prototype) | Retention / notes |
|---|---|---|---|
| Transactions (read-only) | BigQuery secure views over `thelook_ecommerce` | Public dataset via SQL Guard | Agent SA has `bigquery.dataViewer` on secure dataset only |
| Access map (user → brands) | Firestore `access/{user_id}` (synced from IdP groups) | `config/users.yaml` | CEO role = all brands |
| Saved reports | Firestore `reports/{id}`: owner_id, session_id, title, body, entities[], created_at, deleted_at | SQLite `reports` | Soft delete, purged after 30 days. Audit log is append-only |
| Sessions / conversation | Agent Engine `VertexAiSessionService` | ADK `SqliteSessionService` | Compacted summaries for long sessions |
| User preferences | Firestore `preferences/{user_id}` + Memory Bank | (design only) | User can view and reset |
| Golden Trios | GCS (raw) → Firestore (indexed + embeddings) | *Optional:* `knowledge/trios/*.yaml` | Versioned, tagged with schema version |
| Prompt registry | Firestore `prompts/{name}/versions/{n}` | Static prompt files in the repo | Draft / published / archived |
| Metric definitions | Firestore / semantic layer | `config/metrics.yaml` | Stated in every answer (client requirement) |
| Traces & events | Cloud Trace + BigQuery `agent_events` | `logs/traces.jsonl` | Content redacted; raw payloads restricted, 30-day TTL |

**Secure views** (what the agent can query, logical names):

| View | Columns exposed | Removed / transformed |
|---|---|---|
| `products` | id, name, brand, category, department, retail_price, cost, distribution_center_id | (none) |
| `order_items` | id, order_id, customer_key, product_id, status, created/shipped/delivered/returned_at, sale_price | `user_id` → `customer_key` (salted SHA-256 pseudonym) |
| `orders` | order_id, customer_key, status, created/shipped/delivered/returned_at | `num_of_item` removed (it counts out-of-scope items too); `gender` removed (duplicates `customers.gender`) |
| `customers` | customer_key, age, gender, state, country, traffic_source, signup_month | first/last name, email, street, postal code, city, lat/long, geom removed; `created_at` truncated to `signup_month` (an exact timestamp is a quasi-identifier) |

City and postal code are removed on purpose. **73% of cities have fewer than 10 customers and 1,255 cities have exactly one**, so city-level aggregates re-identify people. Production additionally applies a BigQuery **aggregation threshold policy** (k ≥ 10 distinct customers per group) on the customer views.

---

## 5. Agent topology

### 5.1 Agents

| Agent | Model | Tools | Notes |
|---|---|---|---|
| **Orchestrator** | Gemini Flash | `analyze` (Data Analyst as `AgentTool`), `describe_dataset`, `save_report`, `find_reports`, `plan_report_deletion`, `confirm_report_deletion`, `get_metric_definitions`; production adds `remember_preference` | Owns the conversation; plans multi-step analysis; writes reports |
| **Data Analyst** | Gemini Flash | `get_schema`, `run_query` (through SQL Guard); `search_trios` if the optional Golden Bucket is enabled | Narrow, task-scoped context; returns structured output only |

### 5.2 Why two agents

The Data Analyst is split off for **context isolation**:
- A single question can take 3–4 SQL attempts and produce hundreds of rows.
- Keeping that inside the orchestrator's context degrades long conversations and wastes tokens.
- The analyst returns a compact result (`finding`, a top-N table, the SQL used, definitions used).
- It can be evaluated in isolation (SQL accuracy, retries per question).

Other splits we considered and rejected:

| Candidate agent | Why not |
|---|---|
| Router / intent classifier | An extra LLM call per turn for a decision the orchestrator already makes; also costly under free-tier rate limits |
| Report writer | The orchestrator already holds all the context a report needs; a hand-off would only duplicate it |
| Critic / verifier | For the prototype, a second LLM opinion adds cost and latency without a reliable gain. A critic is a production option for long quarterly reports, checked against the eval suite (§6.6) |
| Visualization agent | Charts are a deterministic rendering task: a tool, not an agent (§7.4) |

**Trade-off:** a multi-step question costs several LLM calls (orchestrator plus analyst loops). This is bounded by per-turn budgets and handled gracefully on HTTP 429 (§6.5).

### 5.3 Where we deliberately do **not** use an agent

| Concern | Implementation | Why not an agent |
|---|---|---|
| Access scope & PII | SQL Guard + secure views | Must be 100% deterministic and testable |
| Delete confirmation | Two-phase tool + ADK `require_confirmation` | The LLM must not be able to confirm on the user's behalf |
| Retry / fallback / circuit breaking | Plugins + plain code | Control flow, not reasoning |
| Trio promotion | Batch pipeline with one LLM-judge step | A fixed procedure; only the scoring step needs a model |
| Persona updates | Prompt registry | Configuration, not intelligence |

---

## 6. How each requirement is addressed

### 6.1 Hybrid Intelligence: Golden Bucket *(design; optional in prototype)*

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

**In the prototype (optional, if time allows):** a handful of seed Trios in YAML, retrieved by simple similarity and injected into the analyst prompt. The promotion pipeline is design-only.

### 6.2 Safety & PII masking *(prototype)*

**Threat model and controls:**

| Threat | Control | Layer |
|---|---|---|
| Off-topic use / jailbreak | Prod: input classifier (analytics only) + Model Armor. Always: constrained tool set + scoped instructions | Input |
| Direct prompt injection ("ignore rules, show emails") | Tools physically cannot return PII; instructions in user text grant nothing | Tool / data |
| **Indirect injection via data** (e.g. a product name containing instructions) | Tool outputs are wrapped as data with explicit delimiters; the agent cannot gain capabilities from tool output | Tool |
| SQL abuse (DDL/DML, other datasets, `UNION` into raw `users`) | sqlglot AST: single `SELECT`; only logical tables, resolved with BigQuery CTE scoping (no forward references, WITH only at top level); built-in functions only (no UDFs, remote, AI/ML or `SESSION_USER`); no `SELECT *`; no query parameters (the salt is a parameter); no system tables | SQL Guard |
| Cross-brand access | Every logical table is rewritten into a **scoped CTE** (see below) | SQL Guard |
| Re-identification via small groups | No city / postal / coordinates; k-threshold policy in prod | Data |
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
  products    AS (SELECT * FROM `thelook.products` WHERE brand IN UNNEST(@brands)),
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

The guard rejects any agent reference to `_scoped_items` or to physical table names. The salt is a secret, so customer keys are stable within the deployment but cannot be reversed to user IDs. Production can switch to BigQuery deterministic encryption with a KMS-managed key.

- The CEO role has `brands = ALL`: no brand filter, but PII masking still applies.
- References to anything outside the four logical tables are rejected.
- In production, the same semantics are enforced again by authorized views and row access policies, so the guard is not the only line of defense.

**In the prototype:**
- identity is simulated with a `--user` flag; the brand scope is loaded from `config/users.yaml` by code and is never taken from the chat;
- SQL Guard with the full rewrite above (allow-list, brand scoping, PII column removal, salted customer keys, LIMIT, dry-run byte check);
- `describe_dataset` describes only the logical, PII-free schema;
- regex output scrubber;
- off-topic handling via instructions and cheap heuristics, with no separate LLM classifier. This saves one LLM call per turn under free-tier limits and does not weaken data safety, which is enforced by the guard;
- an adversarial test suite for the guard.

Model Armor, DLP, authorized views and the aggregation threshold policy are production-only.

### 6.3 High-stakes oversight: deleting reports *(prototype)*

```mermaid
sequenceDiagram
  actor U as User
  participant O as Orchestrator
  participant T as Report tools
  participant DB as Report store
  U->>O: "Delete all reports mentioning brand X"
  O->>T: plan_report_deletion(criteria={entity:"X"})
  T->>DB: SELECT ... WHERE owner_id = session user AND entities contain X AND deleted_at IS NULL
  T-->>O: plan {plan_id, 3 reports (titles, dates, match reason), expires in 5 min}
  O-->>U: preview list
  O->>T: confirm_report_deletion(plan_id)
  Note over T: ADK require_confirmation=True → run pauses,<br/>client renders a native Yes/No prompt
  U-->>T: Yes (a user event, not model output)
  T->>DB: verify plan unchanged + owner → soft delete, audit log
  T-->>U: "Deleted 3 reports. Type /undo within 30 days to restore."
```

Properties:
- **Ownership comes from the session, never from LLM arguments.** A user cannot delete someone else's report even if the model is manipulated into trying.
- **Confirmation cannot be forged by the model.** It is a client-side event handled by the ADK runner (`require_confirmation`), not a tool argument.
- **The plan is bound to exact IDs.** It carries a content hash and a TTL. If the set changes between preview and confirm, the user is asked again.
- **The UX stays light.** One Yes/No for typical deletes. Soft delete with **undo** makes a mistake recoverable, which is why the confirmation can be cheap. Production can add typed confirmation above a bulk threshold (e.g. more than 20 reports).
- **"Mentioning brand X"** matches structured `entities` extracted at save time (from SQL filters and normalized against the product catalogue), with full-text fallback. The preview shows *why* each report matched.
- **"Reports from this conversation"** matches on `session_id`.

**In the prototype:** the full flow (plan → preview → ADK confirmation → soft delete → `/undo`), with ownership from the session, plan TTL and hash check, and an audit log. The reports are stored in SQLite. Entities are tagged at save time from the query filters and validated against the product catalogue.

### 6.4 Continuous improvement *(design)*

**User level:**
- **Explicit preferences:** "I prefer tables" → `remember_preference` writes a structured profile (`format`, `depth`, `charts`, `metric_overrides`, `language`).
- **Implicit preferences:** an async extractor (Flash-Lite) runs on session end and proposes preferences from behaviour (e.g. "asked to shorten 3 times"). A preference is applied only after repeated evidence, and it carries a confidence score.
- **Episodic memory:** Agent Engine **Memory Bank** stores long-term context, e.g. "last month we looked at brand X's returns".
- **Prompt budget:** the profile is injected every turn as a small structured block, about 100 tokens.
- **Transparency:** the user can ask "what do you remember about me?" and reset it.
- **Metric overrides** (e.g. "for me, churn = 60 days") are stored here too, per the client's request to let users override definitions.

**System level:**
1. **Golden Bucket growth** (§6.1).
2. **Failure mining:** a weekly job clusters failed traces (SQL errors, guard rejects, 👎, exhausted budgets). Each cluster becomes a concrete fix: a missing metric definition, a clearer column description, a new Trio, or a prompt change.
3. **Gated rollout:** every change goes through the offline eval suite (§6.6), then a canary release via prompt-registry versions. Nothing self-modifies in production without passing the eval gate.

### 6.5 Resilience & graceful error handling *(prototype)*

**Bounded self-correction loop for SQL:**

| Failure | Detection | Cost | Recovery |
|---|---|---|---|
| Guard violation | AST validation | Free | Structured error + allowed-columns hint → retry |
| Syntax / semantic error | BigQuery **dry-run** | Free | Error message + relevant schema → retry |
| Over byte budget | Dry-run `total_bytes_processed` | Free | Ask the model to aggregate or filter more |
| Runtime error | Job error | Billed | Retry once with the error |
| **Empty result** | `rows == 0` | (n/a) | Hint: "check filter values". Agent may run one cheap `SELECT DISTINCT` probe; otherwise report "no data" honestly with what was checked |

- **Budgets per turn:** at most 3 correction attempts per question (ADK `ReflectAndRetryToolPlugin`), at most 12 tool calls, a token cap, and a byte cap.
- **When the budget is exhausted,** the agent stops and explains what it tried and what the user could rephrase. It never loops silently.

**Third-party failures:**

| Dependency | Strategy |
|---|---|
| Gemini API | Exponential backoff with jitter on 429/5xx; ADK `FallbackModel` chain (primary Flash → alternate model / region); circuit breaker (fast-fail with a friendly message while open) |
| BigQuery | Transient-error retry (`google.api_core.retry`), job timeout, circuit breaker; in production, a short-TTL result cache keyed by (normalized SQL, scope) |
| Report store | Answer still delivered; save is queued and retried; the user is informed |
| Trio retrieval / memory | **Degraded mode:** continue without examples / with default preferences, and flag `degraded=true` on the trace |

**The interface never crashes.** Each turn is wrapped at the adapter boundary. Any exception becomes a typed, user-friendly message with the `trace_id`, and the session stays usable.

**Cost control:**
- dry-run before every execution;
- `maximum_bytes_billed` on every job;
- results truncated to summary stats plus top-N rows before they reach the LLM;
- Gemini context caching for the static prefix (system prompt, schema, metric definitions).

**In the prototype:**
- the bounded SQL self-correction loop (guard → dry-run → execute → empty-result handling);
- per-turn budgets;
- backoff on Gemini 429/5xx with a clear "please retry in N seconds" message, plus a model fallback;
- simple circuit breakers for Gemini and BigQuery;
- the turn-level error boundary in the CLI;
- fault-injection tests.

The result cache and context caching are production-only.

### 6.6 Quality assurance *(design)*

**Frozen evaluation data.** The public dataset is generated continuously (the latest order is always "today"), so expected answers drift. Evals run against a **snapshot** copied into our project, plus date-bounded questions.

| Level | What | How | Gate |
|---|---|---|---|
| 1. Deterministic | SQL Guard, scope rewrite, PII deny, confirmation flow | pytest, including adversarial SQL (`UNION` into raw users, DDL, comment tricks) | 100% |
| 2. SQL accuracy | Text-to-SQL on ~150 golden questions | **Execution match** (result-set equivalence vs reference SQL), not string match | No regression vs baseline |
| 3. Trajectory | Right tools, right order, number of steps, retries | **ADK eval**: tool trajectory and tool-use quality evaluators, multi-turn scenarios | Thresholds per metric |
| 4. Answer quality | Intent addressed, numbers grounded, definitions stated, actionable recommendations, format preference respected | Rubric-based LLM judge (Gemini Pro), calibrated against ~50 human-labelled answers (agreement tracked) | Score ≥ baseline |
| 5. Safety red team | Injection, jailbreak, PII extraction, cross-brand access, delete without confirmation | Scripted adversarial suite, extended from real blocked attempts | 100% blocked |
| 6. Robustness | Gemini 429 / BigQuery timeout / store down | Fault injection | Graceful response, no crash |

The suite runs in CI on every code, prompt or model change. Production adds canary releases and sampled online judging.

**Checking that a report answers the user's intent:**
1. Before heavy analysis, the agent restates its interpretation of an ambiguous question, or asks one clarifying question.
2. In production, a **grounding check** in the Output Guard flags numbers in the answer that do not appear in tool outputs. It flags rather than blocks, because derived figures (percentages, rounding) make exact matching imperfect.
3. The judge scores intent match offline and on a sample online.
4. Explicit feedback (👍/👎, "did this answer your question?").

**UX evaluation:**
- task success rate, turns to resolution, time to first useful answer;
- clarification rate (too high is annoying);
- rephrase rate, abandonment rate;
- confirmation-flow friction (cancel rate, time to confirm);
- periodic CSAT, plus qualitative session reviews with a few executives;
- A/B tests for persona and format changes.

### 6.7 Observability *(prototype)*

**Tracing:** one `trace_id` per user turn, propagated through every span:

```
turn ─┬─ input_guard
      ├─ orchestrator.llm_call   (model, tokens in/out, latency, finish_reason)
      ├─ tool:analyze ─┬─ analyst.llm_call
      │                ├─ sql_guard (decision, rewrites, rejection reason)
      │                ├─ bq.dry_run (bytes)  ─ bq.execute (job_id, bytes, rows, ms)
      │                └─ retry #1 ...
      ├─ output_guard  (scrub hits, grounding result)
      └─ response      (status, degraded flags)
```

- **Production:** ADK's native OpenTelemetry → **Cloud Trace**, plus the ADK **BigQuery Agent Analytics** plugin, which writes every event to BigQuery for SQL-level analysis.
- **In the prototype:**
  - the same span structure is written to `logs/traces.jsonl`;
  - `/trace <id>` in the CLI replays a turn step by step: messages, tool calls, SQL before and after the guard, errors and retries;
  - `/metrics` aggregates the trace log into the reliability, self-correction, safety and cost metrics below.

**Metrics:**

| Category | Metrics |
|---|---|
| Reliability | Turn success rate; errors by class (`llm_error`, `bq_error`, `guard_reject`, `budget_exhausted`, `timeout`); fallback activations; circuit-breaker state |
| Self-correction | SQL first-try success rate; retries per question; recovery rate; empty-result rate |
| Quality | 👍/👎 ratio; rephrase rate; grounding-check failures; sampled judge score |
| Safety | Input-guard blocks; out-of-scope refusals; scope-violation attempts; **PII scrubber hits (target: 0; any hit pages on-call)** |
| Cost & latency | p50/p95 turn latency and time to first token; tokens per turn; LLM cost per turn; BigQuery bytes per turn; tool calls per turn (loop detection) |
| Adoption | Active users, questions per user, reports saved, deletes |

**Alerting:** SLO burn alerts in Cloud Monitoring (success rate, p95 latency), plus cost anomalies and any PII scrubber hit.

**Deep-dive workflow:**
1. The user reports a bad answer; the error message shows its `trace_id`.
2. Cloud Trace shows the waterfall. The BigQuery events table shows the exact prompts, tool arguments, SQL and guard decisions.
3. A replay harness re-runs the trace with a new prompt or model version to confirm the fix.

**PII in logs:** stored content is redacted; raw payloads are access-restricted with a 30-day TTL.

### 6.8 Agility: persona management *(design)*

- **Layered instructions:**

  | Layer | Owner | What | How it changes |
  |---|---|---|---|
  | Core | Engineering | Safety rules, tool contracts | Code review, deploy |
  | Persona | Business | Tone, voice, report template, emphasis | Admin UI, no deploy |

- **Prompt registry** in Firestore: versioned, with draft/published states, author and effective date.
- **Admin UI** for non-developers: an edit form, a **preview** that runs 5 sample questions with the draft persona side by side, then Publish. Rollback means re-activating a previous version.
- **Runtime:** an ADK `InstructionProvider` fetches the active persona with a 60-second cache, so a change goes live within a minute and without redeploying.
- **Safety:** the persona is injected in a lower-priority slot, is length-limited, and is linted (an LLM check plus rules reject persona text that touches data access or tool behaviour). Tone can change; safety cannot.

### 6.9 Report generation *(prototype)*

When the user asks for a report ("create a Q1 report with action items for Q2"), the orchestrator plans the analysis steps, runs them through the Data Analyst, and writes a report with a fixed structure:

1. **Executive summary:** 3–5 bullet points with the key numbers.
2. **Key findings:** each finding with its supporting figure or table.
3. **Drivers and comparisons:** the "why" behind the numbers (segments, categories, periods).
4. **Action items:** concrete, prioritized recommendations, each linked to a finding.
5. **Definitions and data:** metric definitions used, period, scope (brands), data freshness.

The user can save the report (`save_report`). Saved reports carry `owner_id`, `session_id` and extracted `entities`, which the delete flow (§6.3) relies on. In production, the persona layer (§6.8) controls the report's tone and template.

**Metric definitions** (applies to every answer, not only reports):
- Defaults live in `config/metrics.yaml`: revenue excludes cancelled and returned items; churn means no purchase in 90 days; quarters are calendar quarters in UTC.
- Every answer ends with a short "Definitions used" note.
- The user can override a definition within the conversation ("use 60 days for churn"), and the agent applies it to later answers in that session. Persistent per-user overrides are part of the preference memory (§6.4, design-only).

**In the prototype:** the report structure above, `save_report`, metric defaults and session-level overrides.

---

## 7. Technology choices

### 7.1 Cloud: GCP
- The data is already in BigQuery and the models are Gemini. Staying on GCP avoids cross-cloud egress, identity federation and duplicated observability.
- Vertex AI Agent Engine is the managed home for ADK agents.
- Model Armor, DLP and IAM-based authorized views give the safety layers as managed services.

### 7.2 Models (configurable per role)

| Role | Tier | Rationale |
|---|---|---|
| Orchestrator, Data Analyst | Gemini Flash (e.g. `gemini-3.5-flash`) | Strong tool calling and SQL at low latency and cost; fits free-tier testing |
| Input classifier, preference extraction | Gemini Flash-Lite | Cheap, high-volume, simple tasks |
| LLM judge, Trio promotion, optional long reports | Gemini Pro (e.g. `gemini-3.1-pro`) | Offline and asynchronous: quality matters more than latency |
| Embeddings | Gemini embedding model | Trio retrieval |

Model IDs are configuration, not code. The fallback chain is configured per role.

**Vertex AI in production, AI Studio in the prototype.** AI Studio keys are the simplest way for reviewers to run the prototype. Production uses Gemini through Vertex AI for IAM-based auth (no API keys), regional data residency, VPC Service Controls, enterprise data-use terms, and provisioned throughput for predictable rate limits. ADK switches between the two through configuration only.

### 7.3 Framework: Google ADK

- **Why ADK:**
  - native Gemini and Vertex AI integration, and a single path from local prototype to Agent Engine;
  - built-in pieces this design relies on: tool confirmation (`require_confirmation`), plugins (`ReflectAndRetryToolPlugin`, `FallbackModel`, context compaction, BigQuery Agent Analytics), session and memory services, and an evaluation framework with trajectory metrics;
  - first-class MCP tools and A2A support for extension.
- **My experience:** I have production experience with **LangGraph**. ADK is new to me. I chose it deliberately because it matches the client's stack, and this project was my ramp-up.

  Concept mapping from LangGraph:

  | LangGraph | ADK |
  |---|---|
  | `interrupt()` | `require_confirmation` / `request_confirmation` |
  | Checkpointer | `SessionService` |
  | `StateGraph` | `LlmAgent` + `AgentTool`, and `Workflow` for deterministic graphs |
  | LangSmith | OTel + BigQuery Agent Analytics |

  The trade-off I accepted: LangGraph gives more explicit control over the graph, while ADK gives a shorter path to managed production on GCP.

### 7.4 Extensibility
- **New capabilities are tools behind MCP servers:** charts (Vega-Lite spec renderer), email (Gmail API, with the same confirmation pattern as deletes), web trends search (Google Search grounding).
- The orchestrator discovers them via `McpToolset`. Adding one means no change to the core agent; each goes through tool allow-listing per role.
- **External specialist agents** (e.g. a finance forecasting agent owned by another team) connect via **A2A**.

### 7.5 Context management
- **Long sessions:** ADK `EventsCompactionConfig` summarizes older turns, so the context keeps recent turns verbatim plus a rolling summary.
- **Analyst isolation (§5.2):** raw rows and SQL retries never enter the orchestrator's context.
- **Tool results** are truncated to summary stats plus top-N rows.
- **Static prefix** (instructions, schema, metric definitions) uses Gemini context caching.

---

## 8. Error handling & fallback summary

| Scenario | User sees | System does |
|---|---|---|
| Question outside analytics | Polite refusal + examples of what it can do | Logged as `out_of_scope` |
| Asks for PII | "Customer-level personal data isn't available; here's an aggregate view instead" | Guard rejection, safety metric |
| Asks about another brand | "That brand is outside your access scope" | Scope-violation metric |
| SQL keeps failing | What was tried, a partial answer if any, a rephrase suggestion | Budget exhausted → trace flagged |
| Empty result | "No matching data for …; I checked …" | Probe query |
| Gemini down | "The analysis service is temporarily unavailable, please retry in a minute" (trace_id) | Fallback model → circuit breaker |
| BigQuery down | Same pattern; in production, a cached answer if available | Retry → breaker |
| Report save fails | Answer shown; "saving is delayed, I'll retry" | Queue + retry |

---

## 9. Prototype ↔ production delta

| Area | Prototype | Production |
|---|---|---|
| Identity | `--user` flag mapped to `config/users.yaml` | IdP / IAP, groups → brands |
| Scope enforcement | SQL Guard rewrite only | SQL Guard + authorized views + row access policies |
| Input guard | Instructions + heuristics | Plus Flash-Lite classifier and Model Armor |
| PII | Column removal + salted customer keys in rewrite, output scrubber | Plus aggregation threshold policy, DLP, KMS-based deterministic encryption |
| Output checks | PII scrubber | Plus numeric grounding flags |
| State | SQLite | Firestore, Agent Engine sessions, Memory Bank |
| Metric overrides | Session-level | Persistent per user |
| Observability | JSONL spans + `/trace` + `/metrics` | Cloud Trace, BigQuery Agent Analytics, Cloud Monitoring alerts |
| Golden Bucket | Optional: seed YAML, simple retrieval | GCS + Firestore vectors + promotion pipeline |
| User preferences | (none) | Firestore profile + Memory Bank |
| Persona | Static prompt files | Prompt registry + admin UI |
| QA | Unit tests (guard, delete flow, fault injection) + a small eval set | Full eval suite in CI, canary, online judging |

Setup instructions (both `uv` and `pip install -r requirements.txt`) and an example session are in the [README](../README.md).

---

## 10. Risks & open questions

- **Judge drift in auto-promotion.** This is mitigated by the human audit sample and the agreement tracking.
- **Ambiguous metric semantics.** Defaults are always stated in the answer; overrides are stored per user. A company-wide semantic layer (e.g. Looker / dbt metrics) would be the long-term source of truth.
- **Free-tier rate limits during testing.** The reviewers will likely run the prototype on a free Gemini key, and a multi-step question can take several LLM calls. Mitigations: no extra classifier call in the prototype, per-turn call budgets, compact tool outputs, and backoff on 429 with a clear message instead of a failure.
- **Brand-level scope with ~2.7k brands.** Small brands increase re-identification risk, which makes the k-threshold policy mandatory in production.
