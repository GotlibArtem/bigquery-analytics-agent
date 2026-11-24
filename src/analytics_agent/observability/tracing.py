"""OTel-style spans written to logs/traces.jsonl (content redacted).

One trace per user turn; every span carries the turn's trace_id. Spans are written when
they end, one JSON object per line, so a crash loses at most the open spans.
Production replaces this with ADK's OpenTelemetry export to Cloud Trace plus the BigQuery
Agent Analytics plugin; the span names and attributes are kept compatible in spirit.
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
        self.turn: Span | None = None
        self.active_tool_span_id: str | None = None  # parent for spans tools record

    @property
    def trace_id(self) -> str | None:
        return self.turn.trace_id if self.turn else None

    def start_turn(self, session_id: str, user_id: str, message: str) -> Span:
        self.turn = Span(
            trace_id=uuid.uuid4().hex[:16],
            span_id=new_span_id(),
            parent_id=None,
            name="turn",
            start=self.clock(),
            attributes={"session_id": session_id, "user_id": user_id, "message": redact(message)},
        )
        return self.turn

    def end_turn(self, status: str = "ok", **attributes: Any) -> None:
        if self.turn is None:
            return
        self.turn.attributes.update(attributes)
        self.finish(self.turn, status=status)
        self.turn = None

    def start_span(self, name: str, parent_id: str | None = None, **attributes: Any) -> Span:
        trace_id = self.trace_id or "no-turn"
        default_parent = self.turn.span_id if self.turn else None
        return Span(
            trace_id=trace_id,
            span_id=new_span_id(),
            parent_id=parent_id or default_parent,
            name=name,
            start=self.clock(),
            attributes=attributes,
        )

    def finish(self, span: Span, status: str = "ok", **attributes: Any) -> None:
        span.end = self.clock()
        span.status = status
        span.attributes.update(attributes)
        self.write(span)

    def record(
        self, name: str, status: str = "ok", parent_id: str | None = None, **attributes: Any
    ) -> None:
        """A span with no duration of its own (a decision, a counter)."""
        self.finish(self.start_span(name, parent_id=parent_id), status=status, **attributes)

    def write(self, span: Span) -> None:
        line = json.dumps(span.to_record(), default=str, ensure_ascii=False)
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")


def new_span_id() -> str:
    return uuid.uuid4().hex[:12]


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


def load_trace(path: Path, trace_id: str) -> list[dict[str, Any]]:
    """Spans of one turn, in start order. Accepts a unique prefix of the trace id."""
    spans = [s for s in load_spans(path) if s["trace_id"].startswith(trace_id)]
    # Children are written before their parent (spans are written on end), so on equal
    # start times the root goes first.
    return sorted(spans, key=lambda s: (s["start"], s["parent_id"] is not None))
