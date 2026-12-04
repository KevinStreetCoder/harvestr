"""Structured (JSON) logging for the service, stdlib-only (no extra deps).

Prod-ish defaults: one JSON object per line on stdout, so a container log driver
or aggregator can parse it. ``configure_logging`` is idempotent and honors the
service settings (``log_level``, ``log_json``). A request-logging middleware is
provided in :mod:`app`.

Zero-PII still applies to logs: never log request bodies, public keys, tokens,
fingerprints, or client IPs. We log method, path, status, and timing only.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import sys

LOGGER_NAME = "trove.license_service"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": _dt.datetime.fromtimestamp(
                record.created, tz=_dt.timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        # Merge structured extras passed via logger.info(..., extra={"extra": {...}}).
        extra = getattr(record, "extra", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"))


def configure_logging(level: str = "INFO", json_logs: bool = True) -> logging.Logger:
    """Configure and return the service logger. Safe to call more than once."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level.upper())
    logger.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    if json_logs:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)
