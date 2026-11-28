"""OTel-style spans written to logs/traces.jsonl (content redacted).

One trace per user turn; the trace id is the ADK root invocation id, so it also links to
ADK events and BigQuery job labels. Spans are written when they end, one JSON object per
line, so a crash loses at most the open spans. The tracer holds no "current turn": every
call names its trace explicitly, which keeps concurrent sessions apart.
Production replaces this with ADK's OpenTelemetry export to Cloud Trace plus the BigQuery
Agent Analytics plugin.
"""

import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from analytics_agent.guard.output_scrubber import scrub_pii

MAX_TEXT_LENGTH = 2000


@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_id: str | None
    name: str
    start: float  # unix seconds
    end: float | None = None
    status: str = "ok"  # ok | error
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        return int(((self.end or self.start) - self.start) * 1000)

    def to_record(self) -> dict[str, Any]:
        return {**asdict(self), "duration_ms": self.duration_ms}


def redact(text: str) -> str:
    """Scrub PII patterns and cap length before anything reaches the trace log."""
    return scrub_pii(text).text[:MAX_TEXT_LENGTH]


class Tracer:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        self.lock = threading.Lock()
        # Open tool spans by function_call_id, so a tool can parent the spans it records.
        self.open_tool_spans: dict[str, Span] = {}

    def start_span(
        self, trace_id: str, name: str, parent_id: str | None = None, **attributes: Any
    ) -> Span:
        return Span(
            trace_id=trace_id,
            span_id=uuid.uuid4().hex[:12],
            parent_id=parent_id,
            name=name,
            start=self.clock(),
            attributes=attributes,
        )

    def finish(self, span: Span, status: str = "ok", **attributes: Any) -> None:
        span.end = self.clock()
        span.status = status
        span.attributes.update(attributes)
        line = json.dumps(span.to_record(), default=str, ensure_ascii=False)
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")

    def record(
        self,
        trace_id: str,
        name: str,
        status: str = "ok",
        parent_id: str | None = None,
        **attributes: Any,
    ) -> None:
        """A span with no duration of its own (a decision, a check)."""
        self.finish(self.start_span(trace_id, name, parent_id), status, **attributes)

    def open_span_id(self, call_id: str | None) -> str | None:
        span = self.open_tool_spans.get(call_id or "")
        return span.span_id if span else None


def load_spans(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    spans = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                spans.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a torn last line after a crash
    return spans


def load_trace(path: Path, trace_id: str, owner_id: str | None = None) -> list[dict[str, Any]]:
    """Spans of one turn, in start order. Accepts a unique prefix of the trace id.

    With owner_id, only that user's turns can be opened: a trace holds the question, the
    SQL and the answer, so in the chat it is as private as the conversation. A prefix
    that matches several of the visible turns matches none.
    """
    spans = [s for s in load_spans(path) if s["trace_id"].startswith(trace_id)]
    if owner_id is not None:
        owned = {
            s["trace_id"]
            for s in spans
            if s["name"] == "turn" and s["attributes"].get("user_id") == owner_id
        }
        spans = [s for s in spans if s["trace_id"] in owned]
    if not trace_id or len({s["trace_id"] for s in spans}) > 1:
        return []
    # Children are written before their parent (spans are written on end), so on equal
    # start times the root goes first.
    return sorted(spans, key=lambda s: (s["start"], s["parent_id"] is not None))
