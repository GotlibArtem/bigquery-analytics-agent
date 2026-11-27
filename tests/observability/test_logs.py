import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from analytics_agent.observability.logs import configure_logging


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = handlers, level


def test_configure_logging_writes_structured_records_with_the_stack(
    tmp_path: Path, restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "logs" / "agent.log"
    configure_logging(path, verbose=False)

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("analytics_agent.test").exception("turn_failed", extra={"trace_id": "t1"})

    [entry] = [json.loads(line) for line in path.read_text().splitlines()]
    assert entry["event"] == "turn_failed"
    assert entry["trace_id"] == "t1"
    assert "RuntimeError: boom" in entry["exception"]
    assert capsys.readouterr().err == ""  # the terminal stays clean without --verbose
