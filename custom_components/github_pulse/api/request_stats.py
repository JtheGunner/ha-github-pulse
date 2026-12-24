"""Count the HTTP exchanges of the client, in total and per data group."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

current_group: ContextVar[str | None] = ContextVar(
    "github_pulse_current_group", default=None
)
"""The data group whose fetcher is running in the current task, if any.

The coordinator sets it before it runs a group; ``asyncio.gather`` gives every
group its own task and so its own copy of the variable.
"""


class RequestStats:
    """Count requests, the requests open right now and the most open at once."""

    def __init__(self) -> None:
        """Start with every counter at zero."""
        self.total = 0
        self.in_flight = 0
        self.peak_in_flight = 0
        self.per_group: dict[str, int] = {}

    @contextmanager
    def track(self) -> Iterator[None]:
        """Count one request for as long as the block runs."""
        self.total += 1
        if (group := current_group.get()) is not None:
            self.per_group[group] = self.per_group.get(group, 0) + 1
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            yield
        finally:
            self.in_flight -= 1

    def as_dict(self) -> dict[str, Any]:
        """Return a serialisable snapshot of the counters."""
        return {
            "total": self.total,
            "peak_in_flight": self.peak_in_flight,
            "per_group": dict(self.per_group),
        }
