# Token usage and cost

What the agent spends per turn, measured on the prototype. Companion to
[design.md §7.7](design.md); the table is produced by
[scripts/token_report.py](../scripts/token_report.py) from the eval traces.

## What was measured

- One full eval pass on `gemini-3.5-flash-lite`, 27 November 2026: 18 scenarios, three
  runs each, 72 user turns, 251 LLM calls.
- Tokens are the prompt and answer counts the model API reports for every call, as
  recorded in the trace (`llm_call` spans). Thinking tokens, if the model uses any, are
  billed as output and are not recorded, so output may be slightly undercounted.
- No context caching: every call pays for its whole prompt.
- Cost uses the list prices found in November 2026, **$0.30 per million input tokens
  and $2.50 per million output tokens** for Flash-Lite. Prices change; the token counts
  are what to plan with. The script takes prices as arguments.

## Per kind of turn

Median over the runs of the scenarios of each kind.

| Kind of turn | LLM calls | Input tokens | Output tokens | BigQuery | Cost per turn |
|---|---|---|---|---|---|
| Refusal or off-topic (no tool call) | 1 | 2,800–3,100 | 50–70 | none | $0.001 |
| Schema question, saving a definition or a preference | 2 | 5,800–6,300 | 60–270 | none | $0.002–0.003 |
| Lookup (one figure, a table, a comparison) | 4 | 12,700–16,800 | 400–2,000 | 1 query, 7 MB | $0.005–0.010 |
| Follow-up in a conversation: save a report | 2 | about 7,000 | about 220 | none | $0.003 |
| Follow-up: delete with approval, open a saved report | 3 | 11,000–11,800 | 50–270 | none | $0.003–0.004 |
| "Why" question (investigation) | 7 | 35,000–36,000 | 2,400–3,400 | 3–4 queries, 23–39 MB | $0.017–0.020 |
| Report with action items | 7 | 32,000–33,000 | 6,100–6,500 | 3 queries, 26 MB | $0.025–0.028 |

The whole pass used 1,001,440 input and 77,609 output tokens: **$0.49 for three runs of
the suite, about $0.16 per run.**

## Where the tokens go

**The instruction is resent on every call.** Each call carries the agent's full
instruction: about 2,800–3,000 tokens for the orchestrator (rules, metric definitions,
preferences, persona, planning playbooks) and 3,200–3,700 for the analyst (schema, SQL
rules, definitions with SQL, playbooks). A lookup is four calls, so about 12,000 of its
13,000 input tokens are these two instructions sent twice each.

Call by call, input / output tokens:

| Turn | Orchestrator | Analyst | Analyst | Analyst | Analyst | Analyst | Orchestrator |
|---|---|---|---|---|---|---|---|
| Lookup | 2,799 / 85 | 3,222 / 144 | 3,502 / 287 | | | | 3,168 / 105 |
| "Why" question | 2,998 / 111 | 3,715 / 303 | 4,437 / 376 | 6,423 / 409 | 7,302 / 210 | 7,770 / 800 | 3,906 / 356 |
| Report (two analyst runs) | 2,993 / 220 | 3,251 / 1,218 | 3,754 / 448 | 5,424 / 1,235 | 4,983 / 1,200 | 6,681 / 1,581 | 6,021 / 1,158 |

**Query results stay with the analyst.** In the "why" question the analyst's prompt
grows from 3,700 to 7,800 tokens as four result sets come back; the orchestrator's last
call is 3,900, because it receives only the typed result (finding, findings, a table of
at most 15 rows), never the rows or the failed attempts. That is the context isolation
the two-agent split was chosen for (design.md §5.2), visible in numbers. Over the pass
the analyst took 53% of the input tokens and the orchestrator 47%.

**A conversation adds about 350 tokens per earlier turn.** The orchestrator's first call
is 2,960 tokens on the first message of a session, 3,320 on the second and 3,650 on the
third. History holds questions and final answers only; older events are summarized once
the session passes 30,000 tokens (`compaction_token_threshold`).

**Input is most of the tokens, not most of the cost.** Input tokens outnumber output
13 to 1, but output costs eight times more per token: over the pass input is 61% of the
cost. In a report it is the other way round: 6,300 output tokens cost $0.016 against
$0.010 for 33,000 input tokens.

## What it adds up to

A working day of 20 turns per executive, taken as 12 lookups, 4 "why" questions, 2
reports and 2 short turns:

| | Per executive per day | 200 executives, 21 working days |
|---|---|---|
| Input tokens | about 380,000 | about 1.6 billion |
| Output tokens | about 33,000 | about 140 million |
| LLM cost on Flash-Lite | about $0.20 | about $820 a month |
| BigQuery scanned | about 0.25 GB | about 1 TB a month |

Production would run the analyst on Flash, not Flash-Lite. The list prices found for
Flash are several times higher (third-party trackers quote about $1.50 and $9.00 per
million; check the official page), so the same traffic would cost a few thousand dollars
a month before the measures below.

**The worst case is bounded.** A turn stops at 12 LLM calls and 14 tool calls
(design.md §6.5). With prompts of up to about 8,000 tokens that is under 100,000 input
tokens, about $0.05 on Flash-Lite with the output, whatever the model does.

## What would reduce it

1. **Context caching of the instructions.** They are static per user and day and make up
   over 90% of the input of a lookup. The cached-read price found for Flash-Lite is a
   tenth of the input price, which would cut the input cost of a lookup by roughly
   four fifths. The instructions are already built with the static part first for
   this reason. Whether a prefix of about 3,000 tokens meets the minimum cacheable size
   has to be checked per model.
2. **A single-agent fast path for simple lookups:** two calls instead of four, half the
   tokens. Not built; it trades away the isolation for the questions that need it least
   (design.md §5.2).
3. **Report length.** Output dominates the cost of a report, and length is a user
   preference (`depth`): a "brief" report is the cheapest lever there.
4. **A smaller schema block.** The analyst's instruction lists every column of four
   tables; retrieval of the relevant tables would matter on a real warehouse with
   hundreds of them, not on this one.

## Reproduce

```bash
uv run analytics-agent eval --runs 3            # writes logs/evals/<scenario>-<run>/traces.jsonl
uv run python scripts/token_report.py           # per scenario and turn, medians, totals
uv run python scripts/token_report.py --price-in 1.50 --price-out 9.00
```

`/metrics` in the chat shows the same counters for your own session: LLM calls and
tokens per question.
