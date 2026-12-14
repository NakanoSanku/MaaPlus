"""Logging context shared by every MaaPlus module."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_current_instance: ContextVar[str | None] = ContextVar("maaplus_instance", default=None)


def current_instance() -> str | None:
    """Return the active managed instance name in this thread/context, if any."""
    return _current_instance.get()


@contextmanager
def instance_context(name: str | None) -> Iterator[None]:
    """Bind ``current_instance()`` and ``InstanceLogFilter`` within this context."""
    token = _current_instance.set(name)
    try:
        yield
    finally:
        _current_instance.reset(token)


class InstanceLogFilter(logging.Filter):
    """Stamp each record with ``record.instance``: the managed instance name, or ``"-"``.

    A value the caller passed through ``extra={"instance": ...}`` is kept. MaaPlus attaches this
    filter to its own loggers; add it to a handler to stamp records from other loggers too.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "instance"):
            record.instance = _current_instance.get() or "-"
        return True


_FILTER = InstanceLogFilter()


def get_logger(name: str) -> logging.Logger:
    """Return a logger that stamps its records with the current instance.

    A logger's filters do not apply to records propagated from its children, so each MaaPlus
    logger carries the filter itself rather than relying on the ``maaplus`` root logger.
    """
    logger = logging.getLogger(name)
    if _FILTER not in logger.filters:
        logger.addFilter(_FILTER)
    return logger


get_logger("maaplus")
