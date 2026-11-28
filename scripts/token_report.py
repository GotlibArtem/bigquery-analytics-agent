"""Token and BigQuery usage per turn, from the traces of an eval pass.

    uv run analytics-agent eval --runs 3
    uv run python scripts/token_report.py            # reads logs/evals/*/traces.jsonl

Prints the Markdown tables used in docs/token-usage.md: the median turn of every scenario
and the totals of the pass. Prices are parameters because they change; token counts are
what the trace records (prompt and answer tokens as reported by the model API).
"""

import argparse
import statistics
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from analytics_agent.observability.tracing import load_spans

ORCHESTRATOR = "orchestrator"


@dataclass(frozen=True)
class TurnUsage:
    scenario: str
    position: int  # 1 = first message of the conversation
    llm_calls: int
    tokens_in: int
    tokens_out: int
    orchestrator_in: int
    queries: int
    bytes_scanned: int

    def cost(self, price_in: float, price_out: float) -> float:
        return (self.tokens_in * price_in + self.tokens_out * price_out) / 1e6


def tokens(span: dict[str, Any], key: str) -> int:
    return int(span["attributes"].get(key) or 0)


def turns_of_run(scenario: str, spans: list[dict[str, Any]]) -> list[TurnUsage]:
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for span in spans:
        by_trace[span["trace_id"]].append(span)
    ordered = sorted(by_trace.values(), key=lambda group: min(s["start"] for s in group))
    turns = []
    for position, group in enumerate(ordered, 1):
        calls = [s for s in group if s["name"] == "llm_call"]
        queries = [s for s in group if s["name"] == "bigquery"]
        turns.append(
            TurnUsage(
                scenario=scenario,
                position=position,
                llm_calls=len(calls),
                tokens_in=sum(tokens(s, "tokens_in") for s in calls),
                tokens_out=sum(tokens(s, "tokens_out") for s in calls),
                orchestrator_in=sum(
                    tokens(s, "tokens_in")
                    for s in calls
                    if s["attributes"].get("agent") == ORCHESTRATOR
                ),
                queries=len(queries),
                bytes_scanned=sum(tokens(s, "bytes_processed") for s in queries),
            )
        )
    return turns


def load_turns(root: Path) -> list[TurnUsage]:
    turns: list[TurnUsage] = []
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        scenario = run_dir.name.rsplit("-", 1)[0]
        turns.extend(turns_of_run(scenario, load_spans(run_dir / "traces.jsonl")))
    return turns


def report(turns: list[TurnUsage], price_in: float, price_out: float) -> str:
    groups: dict[tuple[str, int], list[TurnUsage]] = defaultdict(list)
    for turn in turns:
        groups[(turn.scenario, turn.position)].append(turn)
    lines = [
        "| Scenario | Turn | LLM calls | Input tokens | of which orchestrator | Output tokens "
        "| Queries | BigQuery MB | Cost, USD |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for (scenario, position), group in groups.items():

        def median(field: str, group: list[TurnUsage] = group) -> float:
            return float(statistics.median(getattr(turn, field) for turn in group))

        cost = statistics.median(turn.cost(price_in, price_out) for turn in group)
        lines.append(
            f"| {scenario} | {position} | {median('llm_calls'):.0f} | {median('tokens_in'):,.0f} "
            f"| {median('orchestrator_in'):,.0f} | {median('tokens_out'):,.0f} "
            f"| {median('queries'):.0f} | {median('bytes_scanned') / 1e6:.0f} | {cost:.4f} |"
        )
    total_in = sum(turn.tokens_in for turn in turns)
    total_out = sum(turn.tokens_out for turn in turns)
    total_cost = sum(turn.cost(price_in, price_out) for turn in turns)
    lines += [
        "",
        f"Turns: {len(turns)}. LLM calls: {sum(turn.llm_calls for turn in turns)}. "
        f"Input tokens: {total_in:,}. Output tokens: {total_out:,}. "
        f"Cost at ${price_in}/M input and ${price_out}/M output: ${total_cost:.2f}.",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--traces", type=Path, default=Path("logs/evals"))
    parser.add_argument("--price-in", type=float, default=0.30, help="USD per 1M input tokens")
    parser.add_argument("--price-out", type=float, default=2.50, help="USD per 1M output tokens")
    args = parser.parse_args()
    print(report(load_turns(args.traces), args.price_in, args.price_out))


if __name__ == "__main__":
    main()
