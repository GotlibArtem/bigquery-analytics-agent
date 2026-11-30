# Token usage and cost

What the agent spends per turn, what was done to bring it down, and what is left.
Companion to [design.md §7.7](design.md); the tables are produced by
[scripts/token_report.py](../scripts/token_report.py) from the eval traces.

## What is measured

- Two full eval passes on `gemini-3.5-flash-lite`, 18 scenarios, three runs each, 72 user
  turns: one on 27 November before the cost work ("before") and one on 30 November on
  the code in this repository ("now").
- The trace records four counters for every model call: prompt tokens, the part of the
  prompt served from the provider's cache, answer tokens and thinking tokens. Flash-Lite
  used no thinking tokens in any call.
- Cost uses the list prices found in November 2026 for Flash-Lite: **$0.30 per million
  input tokens, $0.03 for cached input, $2.50 for output.** They are settings
  (`price_*_per_mtok`), because prices change; the token counts are what to plan with.
- The same numbers are visible while the agent runs: `/metrics` shows tokens, the cached
  share and the LLM cost per question, and every eval scorecard has tokens and cost per
  scenario.

## Per kind of turn, before and now

Median turn of the scenarios of each kind.

| Kind of turn | LLM calls | Input tokens | Output tokens | Cost before | Cost now |
|---|---|---|---|---|---|
| Refusal or off-topic (no tool call) | 1 | about 3,100 | 40–70 | $0.001 | $0.001 |
| Schema question, saving a definition or a preference | 2 | 6,100–6,600 | 60–180 | $0.002–0.003 | $0.002 |
| Lookup (one figure, a table, a comparison) | 4 | 11,300–14,400 | 370–1,200 | $0.005–0.010 | $0.0047–0.0077 |
| Follow-up in a conversation (save, delete, open a report) | 2–3 | 7,100–11,800 | 50–300 | $0.003–0.004 | $0.003–0.004 |
| "Why" question (investigation, 4 queries) | 7 | 35,200, of which 12,200 cached | 2,000 | $0.017–0.020 | $0.013–0.015 |
| Report with action items | 6 (was 7) | 21,500–24,500 (was 32,000–33,000) | 2,800–3,300 (was 6,100–6,500) | $0.025–0.028 | $0.014–0.016 |

The whole pass cost **$0.41 now against $0.49 before**: 1,011,816 input tokens (111,121
from cache) and 55,281 output tokens, against 1,001,440 and 77,609.

A working day of 20 turns per executive (12 lookups, 4 "why" questions, 2 reports, 2
short turns) comes to about **$0.15 per executive per day, $620 a month for 200
executives** (was $0.20 and $820). That is $3 per executive per month on Flash-Lite.

## What was changed

1. **The model no longer types the table or the SQL of its result.** The analyst names
   the query whose rows matter and code attaches those rows as BigQuery returned them.
   Output tokens cost eight times more than input tokens, and this was most of the
   analyst's output. It also removes a class of error: a table that is not retyped
   cannot contain a mistyped digit, which earlier passes had caught twice.
2. **The analyst's instruction carries only what the request needs.** The SQL patterns of
   metrics the request does not use (the churn pattern is the long one) and the rules for
   investigations are left out when they do not apply: 3,200 tokens became 2,400 for a
   lookup, paid on every call of the run.
3. **A report is two analyses, by rule and by limit.** The orchestrator sometimes asked
   for one analysis per quarter, or ran an investigation inside a report. The rule is now
   explicit (a comparison of two periods is one request; investigations are for "why"
   questions only), and code refuses a fourth analysis in a turn.
4. **Cost has limits and an alarm.** A user may spend 2,000,000 tokens per day
   (`daily_token_budget`); the check runs before any model call. Twelve eval scenarios
   carry a cost ceiling, so a change that makes a kind of question more expensive fails
   its scenario. This caught a regression during the work itself: a wording change made
   "save that as a report" re-run the analysis.

## What was tried and did not work: reaching the provider's cache

The instructions are resent on every call and make up over 90% of the input of a lookup,
so caching them looked like the largest saving. The measurement says otherwise.

- The provider caches a repeated prompt prefix automatically, but only from 4,096 tokens,
  in steps of about 2,000. Both instructions are about 3,000 tokens: no call of a lookup
  is cached. Only the later calls of an investigation, whose prompt grows with query
  results, get 4,000 tokens from the cache (the 12,200 in the table above).
- Making the analyst's instruction longer on purpose (all playbooks pinned in a static
  prefix of 6,600 tokens) was measured on five scenarios. The first call of every run
  was never served from the cache, even seconds after an identical prefix; the second
  got 4,063 of 6,820 tokens. **A lookup's analyst input cost rose by 45%.** It was
  reverted.

## What was tried and did not work: shorter tool descriptions

Tool and field descriptions are a third of each prompt, so shortening them looked free.
A full pass said otherwise: input fell by 1.5% and output rose by a third (54,988 to
73,537 tokens), so the pass cost $0.45 instead of $0.41.

- A description is an instruction, not documentation. With "leave empty, the system
  fills it" removed from the table field, the model typed the table again; with
  "investigations only" said once instead of twice, it filled the per-query list for
  lookups, up to twelve entries.
- Hiding a field from the JSON schema does not hide it from the model: ADK builds the
  tool declaration from the fields of the class.
- With both put back, a report still took one more model call than before.

The possible saving was about $0.0002 per question; the change was reverted.

Call by call now, input (of which cached) / output tokens:

| Turn | Orchestrator | Analyst | Analyst | Analyst | Analyst | Analyst | Orchestrator |
|---|---|---|---|---|---|---|---|
| Lookup | 2,955 / 85 | 2,425 / 148 | 2,693 / 131 | | | | 3,216 / 105 |
| "Why" question | 3,154 / 123 | 3,504 / 318 | 4,299 / 220 | 6,117 (4,053) / 181 | 6,788 (4,051) / 207 | 7,491 (4,050) / 456 | 3,870 / 302 |
| Report (two analyst runs) | 3,149 / 223 | 3,402 / 1,062 | 2,997 / 411 | 4,499 / 143 | 5,577 / 387 | | 4,909 / 1,076 |

The analyst's prompt grows as result sets come back; the orchestrator's last call does
not, because it receives the typed result and never the rows or the failed attempts.
That is the context isolation the two-agent split was chosen for (design.md §5.2).

## What is left, in order of value

1. **An explicitly created cache for the two instructions.** A cache created once and
   referenced by every call is billed at a tenth of the input price whatever the prompt
   length of a single call, plus storage (about $1 per million tokens per hour, a few
   cents a day here). It would take roughly four fifths off the input cost of a lookup.
   It needs the per-user part of the instruction moved out of the system prompt, a
   cached prefix above the 4,096-token minimum and a job that keeps the cache alive, so
   it is a deployment task, not a prompt change.
2. **A lookup in three calls instead of four.** After the query runs, the analyst makes a
   second call only to write a one-sentence finding that the orchestrator rewrites
   anyway. Returning the code-built result directly would save about a quarter of a
   lookup. It needs the nested run to end on a tool result, which ADK's AgentTool does
   not support as it stands.
3. **Report length.** Output is half the cost of a report, and length is a user
   preference (`depth`).

## A larger model, measured

The same suite, 18 scenarios three times each, was run on `gemini-3.8-flash` on
30 November, at the prices
found for it ($0.75 per million input tokens, $3.75 output, until 31 December; double
after):

| | Flash-Lite | 3.8 Flash |
|---|---|---|
| Whole pass | about $0.40 | $1.67 |
| Lookup | $0.005–0.007, 6–7 s | $0.015–0.028, 25–43 s |
| "Why" question | $0.013–0.015 | $0.058–0.071, 90–120 s |
| Report | $0.014–0.016 | $0.080, about 105 s |
| Thinking tokens | 0 | 184,808 (output: 87,621) |

Two of its 54 runs failed on substance, both by taking one model call more than the
scenario allows; the cost ceilings of the scenarios, set for Flash-Lite prices, are not
counted. It follows the rules better, and it is four times the cost and five times the
wait.
The same traffic as above would cost about $2,500 a month now and twice that from
January, which is where item 1 above pays for itself.

## The worst case is bounded

A turn stops at 12 LLM calls, three analyses and 14 tool calls (design.md §6.5): under
100,000 input tokens, about $0.05 on Flash-Lite, whatever the model does. A user stops
at the daily token budget.

## Reproduce

```bash
uv run analytics-agent eval --runs 3            # writes logs/evals/<scenario>-<run>/traces.jsonl
uv run python scripts/token_report.py           # per scenario and turn, medians, totals
uv run python scripts/token_report.py --price-in 1.50 --price-cached 0.15 --price-out 9.00
```
