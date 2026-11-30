"""Rich rendering for the CLI: answers, confirmations, traces, metrics, eval results."""

from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree

from analytics_agent.observability.metrics import AgentMetrics
from analytics_agent.observability.tracing import load_trace

console = Console()

SPAN_ATTRIBUTES = (
    "agent",
    "model_version",
    "fallback",
    "tokens_in",
    "tokens_out",
    "decision",
    "code",
    "reason",
    "tables",
    "rows",
    "bytes_processed",
    "job_id",
    "llm_calls",
    "tool_calls",
    "sql_failures",
    "budget_refusals",
    "error_class",
    "error",
    "error_message",
    "analyst_status",
    "ungrounded",
    "pii_redactions",
    "trios",
    "rating",
    "min_group_size",
    "kind",
    "confirmed",
)


def answer(text: str, trace_id: str) -> None:
    console.print(Panel(Markdown(text or "_(no answer)_"), title="Agent", border_style="cyan"))
    console.print(f"[dim]trace {short(trace_id)} · /trace for details[/dim]")


def report(title: str, body: str, created: str) -> None:
    console.print(Panel(Markdown(body), title=title, subtitle=created, border_style="blue"))


def confirmation(hint: str) -> None:
    console.print(Panel(hint, title="Approval needed", border_style="yellow"))


def error(message: str, trace_id: str = "") -> None:
    suffix = f"\n[dim]trace {short(trace_id)}[/dim]" if trace_id else ""
    console.print(Panel(f"{message}{suffix}", title="Something went wrong", border_style="red"))


def info(message: str) -> None:
    console.print(f"[green]{message}[/green]")


def short(trace_id: str) -> str:
    return trace_id[:14]


def trace(path: Path, trace_id: str, owner_id: str | None = None) -> None:
    spans = load_trace(path, trace_id, owner_id)
    if not spans:
        error(f"No trace found for '{trace_id}'.")
        return
    nodes: dict[str, Tree] = {}
    roots: list[Tree] = []
    for span in spans:
        node = Tree(span_label(span))
        nodes[span["span_id"]] = node
        parent = nodes.get(span.get("parent_id") or "")
        (parent.children.append(node) if parent else roots.append(node))
    for root in roots:
        console.print(root)
    sql = [s["attributes"]["sql"] for s in spans if s["name"] == "sql_guard"]
    for index, statement in enumerate(sql, 1):
        console.print(Panel(statement, title=f"SQL {index} (agent's, before scope rewrite)"))
    for span in spans:
        attrs = span["attributes"]
        if span["name"].startswith("tool:") and attrs.get("finding"):
            lines = [attrs["finding"], *(f"- {item}" for item in attrs.get("findings") or [])]
            lines += [f"caveat: {item}" for item in attrs.get("caveats") or []]
            console.print(Panel("\n".join(lines), title="Analyst result"))
        if span["name"] == "output_guard" and attrs.get("answer"):
            console.print(Panel(Markdown(attrs["answer"]), title="Answer shown to the user"))


def span_label(span: dict[str, Any]) -> str:
    style = "red" if span["status"] == "error" else "green"
    attrs = span["attributes"]
    details = ", ".join(
        f"{key}={attrs[key]}" for key in SPAN_ATTRIBUTES if attrs.get(key) not in (None, "", [])
    )
    message = attrs.get("message")
    text = f'  "{message}"' if message else ""
    return (
        f"[{style}]{span['name']}[/{style}] [dim]{span['duration_ms']} ms[/dim]"
        f"{text} [dim]{details}[/dim]"
    )


def usd(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def metrics(data: AgentMetrics) -> None:
    def pct(value: float | None) -> str:
        return "-" if value is None else f"{value:.0%}"

    def num(value: float | None, unit: str = "") -> str:
        return "-" if value is None else f"{value:,.1f}{unit}"

    rows = [
        ("Reliability", "Questions", str(data.questions)),
        ("Reliability", "Success rate", pct(data.success_rate)),
        ("Reliability", "Errors by class", fmt(data.errors_by_class)),
        ("Reliability", "Fallback model used", str(data.fallback_activations)),
        ("Self-correction", "Questions with SQL", str(data.questions_with_sql)),
        ("Self-correction", "Questions with no failed query", pct(data.sql_first_try_success_rate)),
        ("Self-correction", "Recovered after a failed query", pct(data.sql_recovery_rate)),
        ("Self-correction", "Empty results", pct(data.empty_result_rate)),
        ("Quality", "Answers with ungrounded figures", str(data.ungrounded_answers)),
        ("Quality", "User feedback", fmt(data.feedback)),
        ("Quality", "Analyst runs using Golden Bucket playbooks", str(data.answers_with_playbooks)),
        ("Safety", "Guard rejections", fmt(data.guard_rejections)),
        ("Safety", "PII scrubber hits (target 0)", str(data.pii_redactions)),
        ("Safety", "Delete confirmations", fmt(data.confirmations)),
        (
            "Cost & latency",
            "Latency p50 / p95",
            f"{num(data.latency_p50_s, ' s')} / {num(data.latency_p95_s, ' s')}",
        ),
        ("Cost & latency", "LLM calls per question", num(data.llm_calls_per_question)),
        ("Cost & latency", "Tokens per question", num(data.tokens_per_question)),
        ("Cost & latency", "Input tokens served from cache", pct(data.cached_token_share)),
        (
            "Cost & latency",
            "LLM cost per question / total",
            f"{usd(data.cost_per_question_usd)} / {usd(data.cost_total_usd)}",
        ),
        (
            "Cost & latency",
            "Tool calls per turn (avg / max)",
            f"{num(data.avg_tool_calls_per_turn)} / {data.max_tool_calls_per_turn}",
        ),
        ("Cost & latency", "BigQuery scanned", f"{data.bq_bytes_total / 1e6:,.1f} MB"),
    ]
    table = Table(title="Agent metrics (from the trace log)")
    for column in ("Category", "Metric", "Value"):
        table.add_column(column)
    for row in rows:
        table.add_row(*row)
    console.print(table)


def fmt(values: dict[str, int]) -> str:
    return ", ".join(f"{key}: {value}" for key, value in values.items()) or "-"
