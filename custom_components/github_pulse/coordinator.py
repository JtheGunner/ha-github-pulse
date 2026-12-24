"""Base coordinator with demand-based data groups and rate-aware polling."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, override

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbiddenError,
    GitHubRateLimitError,
    GitHubTransportError,
    current_group,
)
from .const import DOMAIN, LOGGER
from .models import GitHubPulseConfigEntry

SLOWDOWN_FACTOR = 4
GROUP_TIMEOUT = 180  # seconds
# A group with a minimum interval runs this much early, so polling jitter does
# not push it to the refresh after the one it is due on.
INTERVAL_SLACK = timedelta(minutes=1)

ISSUE_RATE_LIMITED = "rate_limited"
ISSUE_FORBIDDEN = "forbidden"
ISSUE_UNAVAILABLE = "unavailable"
_ISSUE_KINDS = (ISSUE_RATE_LIMITED, ISSUE_FORBIDDEN, ISSUE_UNAVAILABLE)
OUTAGE_STREAK = 2
HTTP_SERVER_ERROR = 500

type GroupFetcher = Callable[[], Awaitable[Any]]
type Clock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class GroupTiming:
    """How long the last fetch of a group took and how many requests it sent."""

    duration: float
    requests: int
    success: bool


class GitHubPulseCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch several independent data groups and merge them into one dict.

    * Only groups in ``active_groups`` are fetched.
    * A group that fails keeps its last good value; the error is kept in
      :attr:`errors`. The update only fails when every active group failed.
    * A group that takes longer than ``group_timeout`` seconds counts as a
      failed group (a transport error), so one hanging request cannot hold
      the whole refresh.
    * A group with an entry in ``group_intervals`` is skipped while its last
      success is younger than that interval; it keeps its value and its error.
    * Groups in ``background_groups`` are left out of the first refresh, so
      setup only waits for cheap data. :meth:`async_load_background_groups`
      fetches them afterwards; its failure never fails the coordinator.
    * Background groups also in ``heavy_groups`` send many requests. They load
      separately, so the light ones need not queue behind them.
    * An authentication error starts reauthentication.
    * A rate-limit or permission error raises a repair issue at once, an outage
      (network error or GitHub 5xx) after ``OUTAGE_STREAK`` failed refreshes in
      a row. The issue clears once the group refreshes again.
    * While the rate budget of ``rate_resource`` is low, polling slows down.
    """

    config_entry: GitHubPulseConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: GitHubPulseConfigEntry,
        *,
        name: str,
        client: GitHubClient,
        update_interval: timedelta,
        groups: Mapping[str, GroupFetcher],
        active_groups: Collection[str],
        rate_resource: str = "graphql",
        kind: str | None = None,
        group_timeout: float = GROUP_TIMEOUT,
        group_intervals: Mapping[str, timedelta] | None = None,
        background_groups: Collection[str] = (),
        heavy_groups: Collection[str] = (),
        clock: Clock = time.monotonic,
    ) -> None:
        """Create the coordinator for the given groups.

        ``kind`` names the coordinator in request statistics and diagnostics;
        unlike ``name`` it never contains text the user wrote.
        """
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=name,
            update_interval=update_interval,
        )
        self.client = client
        self.errors: dict[str, str] = {}
        self.kind = kind or name
        self.timings: dict[str, GroupTiming] = {}
        self._groups = dict(groups)
        self._active = frozenset(active_groups) & self._groups.keys()
        self._base_interval = update_interval
        self._rate_resource = rate_resource
        self._outage_streaks: dict[str, int] = {}
        self._group_timeout = group_timeout
        self._group_intervals = dict(group_intervals or {})
        self._background = frozenset(background_groups) & self._active
        self._heavy = frozenset(heavy_groups) & self._background
        self._clock = clock
        self._last_success: dict[str, float] = {}
        self._first_refresh_done = False
        self._background_load: frozenset[str] | None = None

    @property
    def active_groups(self) -> frozenset[str]:
        """Return the groups fetched on every refresh."""
        return self._active

    @property
    def has_background_groups(self) -> bool:
        """Return whether some active groups wait for a load after setup."""
        return bool(self._background)

    async def async_load_background_groups(self, *, heavy: bool) -> None:
        """Fetch only the heavy or light background groups; this cannot fail.

        A failing group keeps the coordinator available: its error is kept in
        :attr:`errors` and its entities stay unavailable until it loads.
        """
        groups = self._heavy if heavy else self._background - self._heavy
        if not groups:
            return
        self._background_load = groups
        try:
            await self.async_refresh()
        finally:
            self._background_load = None

    def _initial_data(self) -> dict[str, Any]:
        """Return values that are ready before the first fetch (none by default)."""
        return {}

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch every due group and merge the results."""
        first_refresh = not self._first_refresh_done
        self._first_refresh_done = True
        due = self._due_groups(first_refresh=first_refresh)
        fetched = await asyncio.gather(*(self._fetch(group) for group in due))
        successes = {g: value for g, value, error in fetched if error is None}
        failures = {g: error for g, _, error in fetched if error is not None}

        for error in failures.values():
            if isinstance(error, GitHubAuthError):
                raise ConfigEntryAuthFailed(str(error)) from error
        now = self._clock()
        self._last_success.update(dict.fromkeys(successes, now))
        self.errors = {
            **{g: text for g, text in self.errors.items() if g not in due},
            **{group: str(error) for group, error in failures.items()},
        }
        self._sync_repair_issues(successes, failures)
        self._adapt_interval()

        if failures and not successes and self._background_load is None:
            first = next(iter(failures.values()))
            raise UpdateFailed(f"Error communicating with GitHub: {first}") from first
        base = self.data or {}
        if first_refresh:
            base = {**self._initial_data(), **base}
        return {**base, **successes}

    def _due_groups(self, *, first_refresh: bool) -> list[str]:
        """Return the groups this refresh fetches, in a stable order."""
        if self._background_load is not None:
            candidates = self._background_load
        elif first_refresh:
            candidates = self._active - self._background
        else:
            candidates = self._active
        return sorted(group for group in candidates if self._is_due(group))

    def _is_due(self, group: str) -> bool:
        """Return whether a group's minimum interval has passed."""
        interval = self._group_intervals.get(group)
        last = self._last_success.get(group)
        if interval is None or last is None:
            return True
        return self._clock() - last >= (interval - INTERVAL_SLACK).total_seconds()

    async def _fetch(self, group: str) -> tuple[str, Any, GitHubError | None]:
        """Run one group fetcher, returning its value or its error.

        Its duration and request count are kept in :attr:`timings`.
        """
        key = self.stats_key(group)
        current_group.set(key)
        stats = self.client.stats
        before = stats.per_group.get(key, 0)
        started = time.monotonic()
        try:
            value = await self._fetch_within_timeout(group)
        except GitHubError as err:
            LOGGER.debug("Group %s failed: %s", group, err)
            self._record_timing(group, started, before, success=False)
            return group, None, err
        self._record_timing(group, started, before, success=True)
        return group, value, None

    async def _fetch_within_timeout(self, group: str) -> Any:
        """Run a group fetcher; raise a transport error once it takes too long."""
        try:
            async with asyncio.timeout(self._group_timeout):
                return await self._groups[group]()
        except TimeoutError as err:
            raise GitHubTransportError(
                f"Group {group} timed out after {self._group_timeout:g} s"
            ) from err

    def stats_key(self, group: str) -> str:
        """Return the key the requests of a group are counted under."""
        return f"{self.kind}.{group}"

    def _record_timing(
        self, group: str, started: float, before: int, *, success: bool
    ) -> None:
        requests = self.client.stats.per_group.get(self.stats_key(group), 0) - before
        timing = GroupTiming(time.monotonic() - started, requests, success)
        self.timings[group] = timing
        LOGGER.debug(
            "Group %s of %s took %.2f s, %d requests (success: %s)",
            group,
            self.kind,
            timing.duration,
            timing.requests,
            success,
        )

    def _issue_id(self, group: str, kind: str) -> str:
        return f"{self.config_entry.entry_id}_{self.name}_{group}_{kind}"

    def _sync_repair_issues(
        self, successes: Mapping[str, Any], failures: Mapping[str, GitHubError]
    ) -> None:
        """Raise a repair issue per failing group and clear those that recovered."""
        for group in successes:
            self._outage_streaks.pop(group, None)
            self._clear_issues(group)
        for group, error in failures.items():
            kind = self._issue_kind(group, error)
            if kind is None:
                continue
            self._clear_issues(group, keep=kind)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id(group, kind),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=kind,
                translation_placeholders={
                    "name": self.name or "",
                    "group": group,
                    "reset": _format_reset(error),
                    "detail": str(error),
                },
            )

    def _issue_kind(self, group: str, error: GitHubError) -> str | None:
        """Return the repair issue kind for a failure, or ``None`` for no issue."""
        if isinstance(error, GitHubRateLimitError):
            return ISSUE_RATE_LIMITED
        if isinstance(error, GitHubForbiddenError):
            return ISSUE_FORBIDDEN
        is_outage = isinstance(error, GitHubTransportError) or (
            error.status is not None and error.status >= HTTP_SERVER_ERROR
        )
        if not is_outage:
            self._outage_streaks.pop(group, None)
            return None
        streak = self._outage_streaks.get(group, 0) + 1
        self._outage_streaks[group] = streak
        return ISSUE_UNAVAILABLE if streak >= OUTAGE_STREAK else None

    def _clear_issues(self, group: str, keep: str | None = None) -> None:
        for kind in _ISSUE_KINDS:
            if kind != keep:
                ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(group, kind))

    def _adapt_interval(self) -> None:
        """Slow polling down while the rate budget is nearly spent."""
        low = self.client.budget.is_low(self._rate_resource)
        self.update_interval = (
            self._base_interval * SLOWDOWN_FACTOR if low else self._base_interval
        )


def _format_reset(error: GitHubError) -> str:
    """Return the local time the rate limit resets, or a dash when unknown."""
    reset_at = getattr(error, "reset_at", None)
    if reset_at is None:
        return "-"
    return dt_util.as_local(dt_util.utc_from_timestamp(reset_at)).strftime(
        "%Y-%m-%d %H:%M"
    )
