"""Structured JSON logging helpers for local runs and CloudWatch."""

import json
import logging

from .domain import utc_now


def configure_logging(level_name: str = "INFO") -> None:
    """Configure root logging for both local CLI and AWS Lambda.

    AWS Lambda pre-configures a root handler, so calling basicConfig
    alone leaves the level unchanged unless setLevel is called directly.
    """
    level = getattr(logging, level_name.upper(), logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format="%(message)s")
    root.setLevel(level)


def log_event(
    logger: logging.Logger,
    level: int,
    event_name: str,
    **fields: object,
) -> None:
    """Emit a single-line JSON log record with a UTC timestamp."""
    record: dict[str, object] = {
        "event": event_name,
        "timestamp": utc_now(),
    }
    record.update(fields)
    logger.log(
        level, json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    )
