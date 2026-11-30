"""Finalize the orchestrator's answer in code: PII scrub, grounding check, the note on
left-out small groups, definitions.

The client requires every answer to state the metric definitions it used. The model is
told not to write them; the footer is built here from metrics.yaml plus the user's
overrides, for exactly the metrics the analyst reported applying. Figures in the answer
are checked against this turn's query results; unverified ones are traced and listed in
the answer for the user, never silently dropped or blocked. The PII scrub runs here,
inside the App, so every client gets it and the session history keeps the scrubbed text.
"""

import logging
import re

from analytics_agent.agents.deps import AgentDeps
from analytics_agent.agents.grounding import ungrounded_figures
from analytics_agent.agents.state import (
    METRIC_OVERRIDES,
    StateLike,
    definitions_used,
    turn_queries,
)
from analytics_agent.guard.output_scrubber import scrub_pii
from analytics_agent.semantic.metrics import definitions_footer

logger = logging.getLogger(__name__)

MAX_FLAGGED_SHOWN = 8
# A trailing "Definitions used: ..." line written by the model (optionally followed by
# bullets). Anchored to the end: the phrase inside the body must never cut the answer.
MODEL_DEFINITIONS_LINE = re.compile(
    r"\n+[ \t]*[*_#]*\s*definitions used[*_]*\s*:[^\n]*(?:\n[ \t]*[-*\u2022][^\n]*)*\s*\Z",
    re.IGNORECASE,
)


SMALL_GROUPS_NOTE = (
    "_Groups of fewer than {k} customers are left out to protect individuals, so shares "
    "and totals by customer attribute may not cover every customer._"
)
# The model said it itself: the group size together with what happened to such groups,
# in one sentence. "Fewer than 20 customers bought it" is not that.
LEFT_OUT = r"(?:left out|not shown|excluded|omitted|hidden|removed|suppressed)"
SMALL_GROUP = r"(?:fewer|less) than \d+ customers"
SMALL_GROUPS_MENTION = re.compile(
    rf"{SMALL_GROUP}[^.\n]*{LEFT_OUT}|{LEFT_OUT}[^.\n]*{SMALL_GROUP}", re.IGNORECASE
)


def finalize_answer(deps: AgentDeps, text: str, state: StateLike, invocation_id: str) -> str:
    scrubbed = scrub_pii(MODEL_DEFINITIONS_LINE.sub("", text).rstrip())
    body = scrubbed.text
    if scrubbed.redactions:
        # Should never fire: the scoped views expose no PII columns. If it does, a layer
        # above failed, so it is traced as an error and counted in /metrics.
        logger.error("answer_pii_redacted", extra={"redactions": scrubbed.redactions})
        deps.tracer.record(
            invocation_id,
            "output_guard",
            "error",
            None,
            pii_redactions=sum(scrubbed.redactions.values()),
        )

    queries = turn_queries(state, invocation_id)
    ungrounded = ungrounded_figures(body, queries)
    if ungrounded:
        logger.warning("answer_ungrounded_figures", extra={"figures": ungrounded})
        deps.tracer.record(invocation_id, "grounding_check", "error", None, ungrounded=ungrounded)
        body += (
            "\n\n_Not verified against the query results (calculated by the assistant, "
            f"please double-check): {', '.join(ungrounded[:MAX_FLAGGED_SHOWN])}._"
        )

    # The analyst is asked to pass this on as a caveat and the orchestrator to repeat it;
    # an answer about groups of people must say it whatever the two models did.
    group_size = max((int(query.get("min_group_size") or 0) for query in queries), default=0)
    if group_size and not SMALL_GROUPS_MENTION.search(body):
        body += "\n\n" + SMALL_GROUPS_NOTE.format(k=group_size)

    used = definitions_used(state)
    if not used and queries:
        # Data was queried but the analyst named no metric: state every definition
        # rather than none (the client requires definitions in each answer).
        used = list(deps.metrics.metrics)
    footer = definitions_footer(deps.metrics, state.get(METRIC_OVERRIDES) or {}, used)
    return f"{body}\n\n{footer}" if footer else body
