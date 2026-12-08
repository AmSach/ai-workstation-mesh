"""Shared foundation utilities for ai-workstation-mesh: canonical root path and JSON logging.

All scripts (`workstation_mesh.py`, `mesh_agent_bridge.py`, `ci_preflight.py`) import downward
from this module. This file imports only Python standard library packages.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent


class _StructuredJsonFormatter(logging.Formatter):
    """Format log records as single-line JSON while scrubbing credential-like keys."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            for field_key, field_val in extra_fields.items():
                if any(secret_tok in str(field_key).lower() for secret_tok in ("token", "secret", "password", "api_key")):
                    continue
                payload[field_key] = field_val
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
            payload["traceback"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def get_logger(name: str = "mesh") -> logging.Logger:
    """Return a structured JSON logger configured once without duplicating handlers."""
    logger = logging.getLogger(name)
    if not getattr(logger, "_mesh_configured", False):
        if not logger.handlers:
            stream_handler = logging.StreamHandler(sys.stdout)
            stream_handler.setFormatter(_StructuredJsonFormatter())
            logger.addHandler(stream_handler)
        level_name = os.getenv("MESH_LOG_LEVEL", "INFO").upper()
        logger.setLevel(getattr(logging, level_name, logging.INFO))
        logger.propagate = False
        logger._mesh_configured = True  # type: ignore[attr-defined]
    return logger
