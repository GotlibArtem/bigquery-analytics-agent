"""Metadata loads (date range, catalogue) while BigQuery is down."""

from pathlib import Path
from typing import Any

import pytest

from analytics_agent.agents.deps import (
    BOUNDS_TTL_S,
    FAILURE_TTL_S,
    AgentDeps,
    MetadataUnavailableError,
)
from analytics_agent.agents.state import ToolEnv
from analytics_agent.agents.tools import find_reports_core, save_report_core
from tests.agents.conftest import make_deps


class DownClient:
    def __init__(self) -> None:
        self.calls = 0

    def query(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise ConnectionError("BigQuery is down")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def down(tmp_path: Path, clock: Clock) -> AgentDeps:
    deps = make_deps(tmp_path)
    deps.bigquery.client = DownClient()  # type: ignore[attr-defined]
    deps.clock = clock
    return deps


def test_data_range_is_unknown_and_asks_bigquery_once_a_minute(
    down: AgentDeps, clock: Clock
) -> None:
    down.bounds_cache = None

    answers = [down.data_range() for _ in range(5)]  # five LLM calls of one turn
    clock.now += FAILURE_TTL_S + 1
    down.data_range()

    assert answers == ["unknown"] * 5
    assert down.bigquery.client.calls == 2


def test_data_range_keeps_the_last_known_range_when_a_refresh_fails(
    down: AgentDeps, clock: Clock
) -> None:
    down.bounds_expire_at = clock.now  # the cached range is due for a refresh

    assert down.data_range() == "2019-01-01 to 2026-11-25 (UTC)"
    clock.now += BOUNDS_TTL_S - 1
    down.data_range()

    assert down.bigquery.client.calls == 1


def test_catalogue_failure_is_a_typed_error(down: AgentDeps) -> None:
    down.catalogue_cache = None

    with pytest.raises(MetadataUnavailableError):
        down.catalogue()


def test_report_is_saved_while_bigquery_is_down(down: AgentDeps) -> None:
    down.catalogue_cache = None
    env = ToolEnv(deps=down, user_id="apparel_manager", session_id="s", invocation_id="t", state={})

    result = save_report_core(env, "Levi's revenue", "Levi's made $5,652.31 in Q3.")

    assert result["status"] == "ok"
    [found] = find_reports_core(env, "Levi's", False)["reports"]
    assert found["title"] == "Levi's revenue"
