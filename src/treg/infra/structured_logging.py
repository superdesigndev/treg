"""Plain event output scoped to named loggers, without configuring the application root."""
from __future__ import annotations

import logging

_MCP_SESSION_END = "Terminating session"


def get_logger(name: str) -> logging.Logger:
    """Keep JSON on one physical line while preserving inherited levels and explicit sinks.

    The default sink bypasses wrapping root formatters. Operators can configure the named
    logger's handlers and filters explicitly; an existing named handler is left untouched.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler())
        logger.propagate = False
    return logger


def _not_session_end(record: logging.LogRecord) -> bool:
    return record.levelno > logging.INFO or not str(record.msg).startswith(_MCP_SESSION_END)


def apply_access_log(enabled: bool) -> None:
    """With `enabled` false, stop Uvicorn's access lines and the MCP SDK's line per ended session.

    Call it from the app's lifespan: each worker configures Uvicorn's loggers before that and accepts
    connections after it. A connection asks `hasHandlers()` once, and builds no line without one.
    """
    if enabled:
        return
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    logging.getLogger("mcp.server.streamable_http").addFilter(_not_session_end)
