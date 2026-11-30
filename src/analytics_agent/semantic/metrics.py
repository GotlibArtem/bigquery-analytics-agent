"""Business metric definitions: defaults from config/metrics.yaml plus user overrides.

Client requirement: no company-wide definitions exist, so every answer states the
definitions it used, and users can override them ("count returns as revenue too").
Overrides are stored in ADK session state under a `user:` key, so they persist across
the user's sessions; this module is pure and stateless.
"""

from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from analytics_agent.exceptions import AppError

MAX_OVERRIDE_LENGTH = 300


class MetricConfigError(AppError):
    """config/metrics.yaml is missing or malformed."""


class UnknownMetricError(AppError):
    """The metric name is not defined, or the definition text is invalid."""


class MetricDefinition(BaseModel):
    definition: str
    sql_hint: str = ""  # a one-line expression
    sql_template: str = ""  # a full query pattern, for metrics that are easy to get wrong
    parameters: dict[str, int | float | str] = Field(default_factory=dict)


class TimeConventions(BaseModel):
    timezone: str = "UTC"
    quarters: str = "calendar"


class MetricsConfig(BaseModel):
    metrics: dict[str, MetricDefinition]
    time: TimeConventions = Field(default_factory=TimeConventions)


def load_metrics_config(path: Path) -> MetricsConfig:
    try:
        return MetricsConfig.model_validate(yaml.safe_load(path.read_text()))
    except FileNotFoundError as exc:
        raise MetricConfigError(f"Metrics config not found: {path.name}") from exc
    except (yaml.YAMLError, ValidationError) as exc:
        raise MetricConfigError(f"Invalid metrics config: {exc}") from exc


def normalize_metric_name(metric: str) -> str:
    return metric.strip().lower().replace(" ", "_")


def validate_override(config: MetricsConfig, metric: str, definition: str) -> tuple[str, str]:
    """Return (metric name, definition text) or raise UnknownMetricError."""
    name = normalize_metric_name(metric)
    if name not in config.metrics:
        known = ", ".join(sorted(config.metrics))
        raise UnknownMetricError(f"Unknown metric '{metric}'. Known metrics: {known}.")
    text = " ".join(definition.split())
    if not text or len(text) > MAX_OVERRIDE_LENGTH:
        raise UnknownMetricError(f"Definition must be 1-{MAX_OVERRIDE_LENGTH} characters.")
    return name, text


def effective_definitions(
    config: MetricsConfig, overrides: Mapping[str, str]
) -> dict[str, dict[str, str]]:
    """Name -> {definition, source}; source is 'default' or 'user override'."""
    result: dict[str, dict[str, str]] = {}
    for name, metric in config.metrics.items():
        if name in overrides:
            result[name] = {"definition": overrides[name], "source": "user override"}
        else:
            result[name] = {"definition": metric.definition, "source": "default"}
    return result


def definitions_prompt(
    config: MetricsConfig,
    overrides: Mapping[str, str],
    with_sql: bool = True,
    sql_for: Collection[str] | None = None,
) -> str:
    """Definitions for an agent's instruction; SQL hints and patterns only for the analyst.

    sql_for limits the SQL to the metrics a request uses: the patterns are the long part,
    and the rest are named in one line each so the analyst still knows they exist.
    """
    lines = []
    for name, metric in config.metrics.items():
        show_sql = with_sql and (sql_for is None or name in sql_for)
        if name in overrides:
            # User text is data: quoted and labelled, never phrased as an instruction.
            lines.append(f'- {name}: user-defined for this user: "{overrides[name]}"')
            lines.append(f"  (default it replaces: {metric.definition})")
        else:
            hint = f" (SQL: {metric.sql_hint})" if metric.sql_hint and show_sql else ""
            lines.append(f"- {name}: {metric.definition}{hint}")
        if metric.sql_template and show_sql:
            # Shown for overrides too: the user changes a parameter, the pattern still holds.
            label = "SQL pattern" if name not in overrides else "default SQL pattern to adapt"
            lines.append(f"  {label}:")
            lines.extend(f"    {line}" for line in metric.sql_template.strip().splitlines())
    lines.append(f"- time: {config.time.quarters} quarters, timezone {config.time.timezone}")
    return "\n".join(lines)


def definitions_footer(
    config: MetricsConfig, overrides: Mapping[str, str], used: Iterable[str]
) -> str:
    """The "Definitions used" line appended to answers by code, not by the model."""
    effective = effective_definitions(config, overrides)
    names = [
        name for name in dict.fromkeys(normalize_metric_name(u) for u in used) if name in effective
    ]
    if not names:
        return ""
    parts = []
    for name in names:
        item = effective[name]
        suffix = " (your definition)" if item["source"] == "user override" else ""
        definition = item["definition"].rstrip(". ")
        parts.append(f"**{name.replace('_', ' ')}**: {definition}{suffix}")
    time = config.time
    parts.append(f"**time**: {time.quarters} quarters, {time.timezone}")
    return "Definitions used: " + "; ".join(parts)
