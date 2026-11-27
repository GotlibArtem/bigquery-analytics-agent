"""The Golden Bucket: Trios (question -> approach + SQL -> report) written by analysts.

The agent uses them as playbooks: for a new request it retrieves the most similar past
questions and follows how an analyst approached them. Trios carry reasoning, never
facts: numbers are always recomputed, and SQL patterns contain no brand names, so a Trio
is safe to show to a user with any scope. A report excerpt that does hold scoped facts
is never put into a prompt.

Prototype: YAML files in knowledge/golden_bucket/ and lexical retrieval (TF-IDF cosine),
which costs no model calls. Production: GCS + Firestore vector search and the promotion
pipeline (docs/design.md §6.1); the interface (`search`) stays the same.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from analytics_agent.exceptions import AppError

SCHEMA_VERSION = 1
MAX_TRACED_RUNS = 1000
TOKEN = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "the",
        "their",
        "this",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "which",
        "who",
        "with",
        "you",
        "your",
    ]
)


class GoldenBucketError(AppError):
    """A Trio file is missing a field or is malformed."""


class Provenance(BaseModel):
    source: str = "human"  # human | auto_promoted
    author: str = "analytics_team"
    quality: float = Field(default=1.0, ge=0, le=1)


class Trio(BaseModel):
    id: str
    question: str
    also_asked: list[str] = Field(default_factory=list)
    intent: list[str] = Field(default_factory=list)
    approach: str
    sql_template: str = ""  # logical schema, no literal brand names
    metric_definitions: list[str] = Field(default_factory=list)
    report_excerpt: str = ""
    contains_scoped_facts: bool = False  # if true, the excerpt is never shown
    provenance: Provenance = Field(default_factory=Provenance)
    schema_version: int = SCHEMA_VERSION

    def search_text(self) -> str:
        return " ".join([self.question, *self.also_asked, *self.intent])

    def plan(self) -> str:
        """For the orchestrator: which analyses to ask for. No SQL: it writes none."""
        lines = [f"[{self.id}] Question: {self.question}", "Approach:"]
        lines.extend(f"  {line}" for line in self.approach.strip().splitlines())
        return "\n".join(lines)

    def playbook(self) -> str:
        """What the analyst agent is shown: reasoning and a query pattern, no facts."""
        lines = [f"[{self.id}] Question: {self.question}", "Approach:"]
        lines.extend(f"  {line}" for line in self.approach.strip().splitlines())
        if self.sql_template.strip():
            lines.append("SQL pattern (adapt the dates, filters and breakdown):")
            lines.extend(f"  {line}" for line in self.sql_template.strip().splitlines())
        if self.report_excerpt and not self.contains_scoped_facts:
            lines.append(f"How the analyst reported it: {self.report_excerpt}")
        return "\n".join(lines)


@dataclass(frozen=True)
class TrioMatch:
    trio: Trio
    score: float


def tokens(text: str) -> list[str]:
    words = (word for word in TOKEN.findall(text.lower()) if word not in STOPWORDS)
    return [word[:-1] if len(word) > 3 and word.endswith("s") else word for word in words]


class GoldenBucket:
    def __init__(self, trios: list[Trio]) -> None:
        self.trios = [trio for trio in trios if trio.schema_version == SCHEMA_VERSION]
        counts = [Counter(tokens(trio.search_text())) for trio in self.trios]
        documents = len(counts)
        frequency = Counter(word for count in counts for word in count)
        self.idf = {word: math.log((1 + documents) / (1 + n)) + 1 for word, n in frequency.items()}
        self.vectors = [self.weigh(count) for count in counts]
        self.traced: set[str] = set()

    def mark_traced(self, run_id: str) -> bool:
        """True the first time a run asks: retrieval is traced once, not per LLM call."""
        if run_id in self.traced:
            return False
        if len(self.traced) > MAX_TRACED_RUNS:
            self.traced.clear()
        self.traced.add(run_id)
        return True

    @classmethod
    def load(cls, directory: Path) -> "GoldenBucket":
        """Every *.yaml file in the directory is one Trio; a missing directory is empty."""
        trios = []
        for path in sorted(directory.glob("*.yaml")) if directory.is_dir() else []:
            try:
                trios.append(Trio.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))))
            except (yaml.YAMLError, ValidationError) as exc:
                raise GoldenBucketError(f"Invalid Trio file {path.name}: {exc}") from exc
        return cls(trios)

    def weigh(self, count: Counter[str]) -> dict[str, float]:
        vector = {word: n * self.idf.get(word, 0.0) for word, n in count.items()}
        norm = math.sqrt(sum(value * value for value in vector.values()))
        return {word: value / norm for word, value in vector.items()} if norm else {}

    def search(self, query: str, limit: int = 2, min_score: float = 0.25) -> list[TrioMatch]:
        """The Trios most similar to the request, best first; none if nothing is close."""
        wanted = self.weigh(Counter(tokens(query)))
        matches = [
            TrioMatch(trio, sum(weight * vector.get(word, 0.0) for word, weight in wanted.items()))
            for trio, vector in zip(self.trios, self.vectors, strict=True)
        ]
        close = [match for match in matches if match.score >= min_score]
        return sorted(close, key=lambda match: match.score, reverse=True)[:limit]
