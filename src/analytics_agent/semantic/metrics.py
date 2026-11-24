"""Load default metric definitions from config/metrics.yaml and apply session-level overrides.

Client requirement: no company-wide definitions exist, so every answer states the
definitions it used, and users can override them ("count returns as revenue too").
Overrides live for the session; production persists them as user preferences.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from analytics_agent.exceptions import AppError

MAX_OVERRIDE_LENGTH = 300


class MetricConfigError(AppError):
    """config/metrics.yaml is missing or malformed."""


class UnknownMetricError(AppError):
    """The metric name is not defined."""


class MetricDefinition(BaseModel):
    definition: str
    sql_hint: str = ""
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


class SessionMetrics:
    """Effective definitions for one session: defaults plus the user's overrides."""

    def __init__(self, config: MetricsConfig) -> None:
        self.config = config
        self.overrides: dict[str, str] = {}

    def override(self, metric: str, definition: str) -> None:
        name = metric.strip().lower().replace(" ", "_")
        if name not in self.config.metrics:
            known = ", ".join(sorted(self.config.metrics))
            raise UnknownMetricError(f"Unknown metric '{metric}'. Known metrics: {known}.")
        text = definition.strip()
        if not text or len(text) > MAX_OVERRIDE_LENGTH:
            raise UnknownMetricError(
                f"Definition must be 1-{MAX_OVERRIDE_LENGTH} characters of plain text."
            )
        self.overrides[name] = text

    def reset(self, metric: str | None = None) -> None:
        if metric is None:
            self.overrides.clear()
        else:
            self.overrides.pop(metric.strip().lower(), None)

    def effective(self) -> dict[str, dict[str, str]]:
        """Name -> {definition, source, sql_hint}; source is 'default' or 'user override'."""
        result: dict[str, dict[str, str]] = {}
        for name, metric in self.config.metrics.items():
            if name in self.overrides:
                result[name] = {"definition": self.overrides[name], "source": "user override"}
            else:
                result[name] = {
                    "definition": metric.definition,
                    "source": "default",
                    "sql_hint": metric.sql_hint,
                }
        return result

    def as_prompt(self) -> str:
        lines = [
            f"- {name}: {item['definition']}"
            + (" (user override for this session)" if item["source"] == "user override" else "")
            for name, item in self.effective().items()
        ]
        time = self.config.time
        lines.append(f"- time: {time.quarters} quarters, timezone {time.timezone}")
        return "\n".join(lines)
