"""Structured application log: one JSON object per line in logs/agent.log.

The trace says what a turn did; the log says why something failed (it keeps the stack
trace of unexpected errors). The terminal stays clean unless --verbose is given.
Production ships the same records to Cloud Logging.
"""

import json
import logging
import warnings
from pathlib import Path
from typing import Any

STANDARD_ATTRIBUTES = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
THIRD_PARTY_LOGGERS = ("google_adk", "google_genai", "google", "httpx", "urllib3")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "at": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        entry.update(
            {key: value for key, value in record.__dict__.items() if key not in STANDARD_ATTRIBUTES}
        )
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(log_path: Path, verbose: bool) -> None:
    """Everything at INFO and above goes to the log file; the terminal only with --verbose."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(JsonFormatter())
    handlers: list[logging.Handler] = [file_handler]
    if verbose:
        handlers.append(logging.StreamHandler())
    else:
        warnings.filterwarnings("ignore")
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    for name in THIRD_PARTY_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO if verbose else logging.WARNING)
