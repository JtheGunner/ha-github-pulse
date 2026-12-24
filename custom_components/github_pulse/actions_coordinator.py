"""Coordinator for the workflow runs of repositories with Actions tracking."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .actions_fetch import fetch_runs
from .analytics.actions import WorkflowRun
from .api import (
    GitHubError,
    GitHubForbiddenError,
    GitHubNotFoundError,
    GitHubTransportError,
)
from .const import CONF_ACTIONS, CONF_REPOSITORY, SUBENTRY_REPOSITORY
from .coordinator import HTTP_SERVER_ERROR, GitHubPulseCoordinator, GroupFetcher
from .models import GitHubPulseConfigEntry

GROUP_RUNS = "runs"
DEFAULT_INTERVAL = timedelta(minutes=5)


def actions_repositories(entry: GitHubPulseConfigEntry) -> list[str]:
    """Return the repositories whose workflow runs are tracked."""
    return sorted(
        sub.data[CONF_REPOSITORY]
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_REPOSITORY and sub.data.get(CONF_ACTIONS)
    )


class ActionsCoordinator(GitHubPulseCoordinator):
    """Refresh workflow runs; a repository the token cannot read becomes ``None``.

    The runs cost one request per repository, so they load after setup.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: GitHubPulseConfigEntry,
        *,
        interval: timedelta = DEFAULT_INTERVAL,
        active_groups: Collection[str] = (GROUP_RUNS,),
    ) -> None:
        """Create the coordinator for the entry's Actions repositories."""
        self.repositories = actions_repositories(config_entry)
        groups: dict[str, GroupFetcher] = {GROUP_RUNS: self._fetch_runs}
        super().__init__(
            hass,
            config_entry,
            name="GitHub Pulse actions",
            client=config_entry.runtime_data.client,
            update_interval=interval,
            groups=groups,
            active_groups=active_groups,
            rate_resource="core",
            kind="actions",
            background_groups=(GROUP_RUNS,),
            heavy_groups=(GROUP_RUNS,),
        )

    async def _fetch_runs(self) -> dict[str, list[WorkflowRun] | None]:
        """Fetch the runs of every repository.

        A repository that fails transiently keeps its previous runs; the group
        only fails when every repository failed that way. Authentication and
        rate-limit errors abort the group.
        """
        now = dt_util.utcnow()
        outcomes = await asyncio.gather(
            *(self._fetch_repository(name, now) for name in self.repositories)
        )
        failures = [error for _, error in outcomes if error is not None]
        if failures and len(failures) == len(self.repositories):
            raise failures[0]
        return dict(zip(self.repositories, (runs for runs, _ in outcomes), strict=True))

    async def _fetch_repository(
        self, full_name: str, now: datetime
    ) -> tuple[list[WorkflowRun] | None, GitHubError | None]:
        """Return the runs of one repository and its transient error, if any.

        Authentication, rate-limit and other lasting errors propagate.
        """
        try:
            return await fetch_runs(self.client, full_name, now), None
        except GitHubForbiddenError, GitHubNotFoundError:
            return None, None
        except GitHubError as err:
            if not _is_transient(err):
                raise
            previous = (self.data or {}).get(GROUP_RUNS, {})
            return previous.get(full_name), err


def _is_transient(error: GitHubError) -> bool:
    """Return whether an error is a network failure or a GitHub server error."""
    return isinstance(error, GitHubTransportError) or (
        error.status is not None and error.status >= HTTP_SERVER_ERROR
    )
