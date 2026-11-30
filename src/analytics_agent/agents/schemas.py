"""Typed hand-off between the orchestrator and the data analyst.

AgentTool turns AnalysisRequest into the tool's parameters and the analyst returns an
AnalysisResult (ADK enforces output_schema on the final answer, tools stay available
during the loop). Typed fields keep periods explicit, carry the metric names used so
code can state the definitions, and stop numbers from being lost in paraphrase. The
table is not typed by the model at all: code attaches the rows of the query it names,
which costs no output tokens and cannot mistype a digit.
Field types stay simple so they work as a Gemini response schema.
"""

from typing import Literal

from pydantic import BaseModel, Field


class AnalysisRequest(BaseModel):
    question: str = Field(description="The analysis to perform, self-contained, in plain words.")
    kind: Literal["lookup", "investigation"] = Field(
        default="lookup",
        description="lookup: one figure, table or comparison. investigation: a 'why' "
        "question, where the gap or change has to be explained by breaking it down.",
    )
    metrics: list[str] = Field(
        default_factory=list,
        description="Metric names from the definitions to use, e.g. ['revenue'].",
    )
    date_from: str | None = Field(default=None, description="Inclusive start, YYYY-MM-DD (UTC).")
    date_to: str | None = Field(default=None, description="Inclusive end, YYYY-MM-DD (UTC).")
    group_by: list[str] = Field(
        default_factory=list, description="Breakdowns, e.g. ['brand', 'month']."
    )


class AnalysisResult(BaseModel):
    status: Literal["ok", "no_data", "failed"] = Field(
        description="ok: answered; no_data: query ran but nothing matched; failed: could not run."
    )
    finding: str = Field(description="The answer in one or two sentences, with the key numbers.")
    findings: list[str] = Field(
        default_factory=list,
        description="Investigations only: what each breakdown showed, one entry per query, "
        "with its numbers. Include breakdowns that showed no difference.",
    )
    table_query: int = Field(
        default=0,
        description="Which of your successful queries holds the key table: 1 for the "
        "first, 2 for the second, ...; 0 for the last one. Its rows are attached to the "
        "result by the system.",
    )
    table_markdown: str = Field(
        default="",
        description="Leave empty. The system fills it with the rows of the query named "
        "in table_query, exactly as BigQuery returned them.",
    )
    metrics_used: list[str] = Field(
        default_factory=list, description="Names of the metric definitions applied."
    )
    caveats: list[str] = Field(
        default_factory=list, description="Truncation, small groups, assumptions made."
    )
