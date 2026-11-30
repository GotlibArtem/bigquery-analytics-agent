"""What a turn costs: tokens priced per kind, and each user's tokens per day.

The trace records four counters for every model call: the prompt, the part of the prompt
the provider served from its cache (billed at a fraction of the input price), the answer
and the thinking tokens (billed as output). Prices are settings, because they change.
"""

import datetime as dt
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from analytics_agent.settings import Settings


@dataclass(frozen=True)
class Prices:
    """USD per million tokens."""

    input: float
    cached_input: float
    output: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "Prices":
        return cls(
            input=settings.price_input_per_mtok,
            cached_input=settings.price_cached_input_per_mtok,
            output=settings.price_output_per_mtok,
        )

    def cost(self, usage: "TokenUsage") -> float:
        fresh = max(usage.tokens_in - usage.tokens_cached, 0)
        billed_output = usage.tokens_out + usage.tokens_thoughts
        return (
            fresh * self.input
            + usage.tokens_cached * self.cached_input
            + billed_output * self.output
        ) / 1e6


@dataclass(frozen=True)
class TokenUsage:
    tokens_in: int = 0
    tokens_cached: int = 0
    tokens_out: int = 0
    tokens_thoughts: int = 0

    @classmethod
    def of_call(cls, attributes: dict[str, Any]) -> "TokenUsage":
        """From the attributes of an llm_call span."""
        return cls(
            tokens_in=int(attributes.get("tokens_in") or 0),
            tokens_cached=int(attributes.get("tokens_cached") or 0),
            tokens_out=int(attributes.get("tokens_out") or 0),
            tokens_thoughts=int(attributes.get("tokens_thoughts") or 0),
        )

    @property
    def total(self) -> int:
        return self.tokens_in + self.tokens_out + self.tokens_thoughts

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.tokens_in + other.tokens_in,
            self.tokens_cached + other.tokens_cached,
            self.tokens_out + other.tokens_out,
            self.tokens_thoughts + other.tokens_thoughts,
        )


def today_utc() -> str:
    return dt.datetime.now(dt.UTC).date().isoformat()


class UsageLedger:
    """Tokens each user has spent per UTC day, for the daily budget.

    Prototype: one SQLite table. Production: a counter in the gateway's rate limiter.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.lock = threading.Lock()
        with self.lock, self.connection:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS token_usage ("
                "user_id TEXT NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL, "
                "PRIMARY KEY (user_id, day))"
            )

    @classmethod
    def connect(cls, path: Path | str) -> "UsageLedger":
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        return cls(sqlite3.connect(str(path), check_same_thread=False))

    def add(self, user_id: str, tokens: int, day: str | None = None) -> None:
        with self.lock, self.connection:
            self.connection.execute(
                "INSERT INTO token_usage (user_id, day, tokens) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id, day) DO UPDATE SET tokens = tokens + excluded.tokens",
                (user_id, day or today_utc(), tokens),
            )

    def used(self, user_id: str, day: str | None = None) -> int:
        with self.lock:
            row = self.connection.execute(
                "SELECT tokens FROM token_usage WHERE user_id = ? AND day = ?",
                (user_id, day or today_utc()),
            ).fetchone()
        return int(row[0]) if row else 0
