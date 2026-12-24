"""Coordinator for the tracked repositories."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import timedelta

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .analytics.traffic import RepositoryTraffic
from .const import CONF_REPOSITORY, SUBENTRY_REPOSITORY
from .coordinator import GitHubPulseCoordinator, GroupFetcher
from .models import GitHubPulseConfigEntry
from .repository_fetch import (
    RepositorySnapshot,
    fetch_snapshots,
    fetch_total_downloads,
)
from .settings import Settings
from .traffic_fetch import fetch_traffic

GROUP_OVERVIEW = "overview"
GROUP_DOWNLOADS = "downloads"
GROUP_TRAFFIC = "traffic"
REPOSITORY_GROUPS = frozenset({GROUP_OVERVIEW, GROUP_DOWNLOADS, GROUP_TRAFFIC})
# Traffic changes at most hourly and download totals slowly; both cost several
# REST requests per repository, so they are fetched less often and after setup.
GROUP_INTERVALS = {
    GROUP_TRAFFIC: timedelta(hours=1),
    GROUP_DOWNLOADS: timedelta(hours=6),
}
# Every group loads after setup: the overview takes one GraphQL request per batch
# of repositories, which is what setup waited for longest. Without the profile
# module the overview stays in setup, so an unreachable GitHub still retries it.
BACKGROUND_GROUPS = frozenset({GROUP_OVERVIEW, GROUP_TRAFFIC, GROUP_DOWNLOADS})
# These send requests per repository, so they load after the light groups.
HEAVY_GROUPS = frozenset({GROUP_TRAFFIC, GROUP_DOWNLOADS})


def repository_subentries(
    entry: GitHubPulseConfigEntry,
) -> list[tuple[str, ConfigSubentry]]:
    """Return the id and data holder of every repository subentry."""
    return [
        (subentry_id, sub)
        for subentry_id, sub in entry.subentries.items()
        if sub.subentry_type == SUBENTRY_REPOSITORY
    ]


def tracked_repositories(entry: GitHubPulseConfigEntry) -> list[str]:
    """Return the full names of the repositories added as subentries."""
    return sorted(
        sub.data[CONF_REPOSITORY]
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_REPOSITORY
    )


class RepositoryCoordinator(GitHubPulseCoordinator):
    """Refresh all tracked repositories together.

    Every group loads after setup, the overview only when the profile module
    is set up too; traffic and downloads are then fetched again only once
    their interval has passed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: GitHubPulseConfigEntry,
        *,
        settings: Settings,
        active_groups: Collection[str] = REPOSITORY_GROUPS,
        defer_overview: bool = True,
    ) -> None:
        """Create the coordinator for the entry's tracked repositories.

        ``defer_overview`` is false when nothing else in setup reaches GitHub.
        """
        self.repositories = tracked_repositories(config_entry)
        self._zone = settings.contribution_time_zone
        groups: dict[str, GroupFetcher] = {
            GROUP_OVERVIEW: self._fetch_overview,
            GROUP_DOWNLOADS: self._fetch_downloads,
            GROUP_TRAFFIC: self._fetch_traffic,
        }
        super().__init__(
            hass,
            config_entry,
            name="GitHub Pulse repositories",
            client=config_entry.runtime_data.client,
            update_interval=settings.repository_interval,
            groups=groups,
            active_groups=active_groups,
            kind="repositories",
            group_intervals=GROUP_INTERVALS,
            background_groups=(
                BACKGROUND_GROUPS
                if defer_overview
                else BACKGROUND_GROUPS - {GROUP_OVERVIEW}
            ),
            heavy_groups=HEAVY_GROUPS,
        )

    async def _fetch_overview(self) -> dict[str, RepositorySnapshot | None]:
        return await fetch_snapshots(
            self.client,
            self.repositories,
            today=dt_util.now(self._zone).date(),
            zone=self._zone,
            previous=(self.data or {}).get(GROUP_OVERVIEW),
        )

    async def _fetch_downloads(self) -> dict[str, int | None]:
        totals = await asyncio.gather(
            *(fetch_total_downloads(self.client, name) for name in self.repositories)
        )
        return dict(zip(self.repositories, totals, strict=True))

    async def _fetch_traffic(self) -> dict[str, RepositoryTraffic | None]:
        traffic = await asyncio.gather(
            *(fetch_traffic(self.client, name) for name in self.repositories)
        )
        return dict(zip(self.repositories, traffic, strict=True))
