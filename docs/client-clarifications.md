# Client Clarifications (OpsFleet, Slack, 2026-11-23)

Answers from Harry (PM) to the initial questions.

| # | Topic | Answer | Design impact |
|---|---|---|---|
| 1 | "Client X" in delete requests | Any entity named in a report, e.g. a brand or category. No B2B clients in the dataset. | Tag saved reports with mentioned entities (brands, categories, periods) at save time; deletion matches on tags, not fuzzy text. |
| 2 | Access scope | **Brand.** Each manager owns 1+ brands; CEO sees all. Mapping is not in the dataset — define it (config/access table). Customer and order data visible **only through purchases of in-scope products**. | Deterministic row-level scoping: `order_items` filtered by in-scope products is the base; `orders`/`users` only reachable via in-scope items; PII columns never exposed. Small-brand k-anonymity becomes critical. |
| 3 | Golden Bucket approval | Bucket is theoretical, define the Trio format. Approval must scale; human review does not scale. | Automated promotion pipeline: implicit/explicit feedback signals → SQL re-execution → LLM-judge → PII scan → dedup → scope tagging → auto-promote above threshold; human spot-check sampling only. |
| 4 | Metric definitions | No company-wide definition. Use sensible defaults (churn = no purchase in 90 days; revenue excludes cancelled & returned). **State the definition in each answer and let users override.** Calendar quarters, UTC. | Metrics/semantic layer with defaults; definition footnote in every answer; user overrides persisted as user preferences. |

**Scope confirmed:** prototype must cover Safety & PII masking, High-Stakes Oversight (delete confirmation), Resilience, Observability. Everything else is design-only. Lightweight Golden Bucket in prototype is welcome but optional — *design depth matters more than feature count*.

## Dataset facts (smoke test, 2026-11-23)

- ~45 MB total; orders 125k, order_items 182k, products 29k, users 100k.
- Data is generated continuously (latest order = today) → evals need a frozen snapshot or explicit date bounds.
- products: 2,756 brands, 26 categories, 2 departments, 10 distribution centers.
- PII in `users`: first_name, last_name, email, street_address, postal_code, latitude, longitude, user_geom.
- 73% of cities (6,674 / 9,178) have < 10 users; 1,255 cities have exactly 1 user → re-identification risk via geo aggregates.
- Order statuses: Shipped, Complete, Processing, Cancelled, Returned.
