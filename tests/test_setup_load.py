"""Baseline of the load an entry with many repositories puts on GitHub.

These tests pin today's request count and concurrency, so the performance work
(HGP-77, HGP-78) can show its effect: they are expected to change with it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.github_pulse.api import current_group
from custom_components.github_pulse.api.client import MAX_CONCURRENT_REQUESTS
from custom_components.github_pulse.const import (
    CONF_ACTIONS,
    CONF_MODULES,
    CONF_OWNER,
    CONF_REPOSITORY,
    CONF_TOKEN_TYPE,
    DOMAIN,
    SUBENTRY_REPOSITORY,
)
from custom_components.github_pulse.profile_coordinator import PROFILE_GROUPS
from custom_components.github_pulse.repository_coordinator import REPOSITORY_GROUPS
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState, ConfigSubentryData
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.fake_http import FakeResponse, FakeSession, _contribution_response
from tests.test_repository_fetch import RAW
from tests.test_traffic_fetch import RESPONSES as TRAFFIC

NOW = datetime(2026, 10, 25, 12, tzinfo=UTC)
REPOSITORY_COUNT = 45
# Requests of the groups that run with the default sensors: history and
# languages are backfilled in 4 requests each (3 years in chunks of 12 months),
# the repositories go out in batches of 5, and every repository with Actions
# tracking is asked for its runs one after the other.
BASE_GROUPS = {
    "profile.calendar": 1,
    "profile.current": 1,
    "profile.history": 4,
    "profile.languages": 4,
    "repositories.overview": 9,
    "actions.runs": REPOSITORY_COUNT,
}


@pytest.fixture(autouse=True)
def _freeze(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


class _YieldingResponse(FakeResponse):
    """A response that gives other requests a chance to start first."""

    async def __aenter__(self) -> FakeResponse:
        await asyncio.sleep(0)
        return await super().__aenter__()


def _graphql(query: str) -> Any:
    if "repository(owner" in query:
        data: dict[str, Any] = dict.fromkeys(
            re.findall(r"(r\d+): repository", query), RAW
        )
        for alias in re.findall(r"([pi]\d+): search", query):
            data[alias] = {"issueCount": 1}
        return {"data": data}
    if "followers" in query:
        counts = {"followers": {"totalCount": 1}, "following": {"totalCount": 1}}
        return {"data": {"user": counts}}
    return _contribution_response(query).body


def _rest(url: str) -> Any:
    for suffix, body in TRAFFIC.items():
        if url.endswith(suffix):
            return body
    if url.endswith("/releases"):
        return [{"assets": [{"download_count": 1}]}]
    if url.endswith("/actions/runs"):
        return {"workflow_runs": []}
    if url.endswith("/search/issues"):
        return {"total_count": 0, "items": []}
    return []


class _RoutingSession(FakeSession):
    """Answer every endpoint the integration calls, by URL and query."""

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        payload = kwargs.get("json")
        body = _graphql(payload["query"]) if payload else _rest(url)
        return _YieldingResponse(body=body)


def _repository(index: int) -> ConfigSubentryData:
    name = f"octocat/repo-{index:02d}"
    return ConfigSubentryData(
        data={CONF_REPOSITORY: name, CONF_ACTIONS: True},
        subentry_type=SUBENTRY_REPOSITORY,
        title=name,
        unique_id=name,
    )


def _entry(
    count: int, modules: Sequence[str] = ("profile", "repositories")
) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="octocat",
        data={
            CONF_ACCESS_TOKEN: "token",
            CONF_OWNER: "octocat",
            CONF_TOKEN_TYPE: "classic",
            CONF_MODULES: list(modules),
        },
        subentries_data=[_repository(index) for index in range(count)],
    )


async def test_setup_with_many_repositories_baseline(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    """Coordinators, Actions repositories and batches run side by side, capped."""
    patch_session(_RoutingSession())
    entry = _entry(REPOSITORY_COUNT)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    stats = entry.runtime_data.client.stats
    assert stats.per_group == BASE_GROUPS
    assert stats.total == 64
    assert stats.peak_in_flight == MAX_CONCURRENT_REQUESTS


async def test_setup_with_every_repository_group_baseline(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    """With traffic and downloads on, the client keeps 8 requests in flight."""
    patch_session(_RoutingSession())
    entry = _entry(REPOSITORY_COUNT)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.github_pulse._repository_groups",
        return_value=REPOSITORY_GROUPS,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    stats = entry.runtime_data.client.stats
    assert stats.per_group == {
        **BASE_GROUPS,
        "repositories.downloads": REPOSITORY_COUNT,
        "repositories.traffic": 4 * REPOSITORY_COUNT,
    }
    assert stats.total == 289
    assert stats.peak_in_flight == MAX_CONCURRENT_REQUESTS


class _FailingActionsSession(_RoutingSession):
    """Answer like ``_RoutingSession`` but reject the Actions listings."""

    def __init__(
        self,
        actions: FakeResponse,
        overview: FakeResponse | None = None,
        calendar: FakeResponse | None = None,
    ):
        super().__init__()
        self._actions = actions
        self._overview = overview
        self._calendar = calendar

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/actions/runs"):
            return self._actions
        query = (kwargs.get("json") or {}).get("query", "")
        if self._overview and "repository(owner" in query:
            return self._overview
        if self._calendar and "contributionCalendar" in query:
            return self._calendar
        return super().request(method, url, **kwargs)


def _reauth_started(hass: HomeAssistant) -> bool:
    return any(
        flow["context"]["source"] == "reauth"
        for flow in hass.config_entries.flow.async_progress()
    )


async def test_auth_failure_in_a_background_group_starts_reauth(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(
        _FailingActionsSession(FakeResponse(401, {"message": "Bad credentials"}))
    )
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert _reauth_started(hass)


async def test_auth_failure_wins_over_an_unavailable_coordinator(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(
        _FailingActionsSession(
            FakeResponse(200, {"workflow_runs": []}),
            overview=FakeResponse(200, {"errors": [{"type": "SOMETHING"}]}),
            calendar=FakeResponse(401, {"message": "Bad credentials"}),
        )
    )
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert _reauth_started(hass)


async def test_a_failing_actions_listing_keeps_the_entry_loaded(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(
        _FailingActionsSession(FakeResponse(422, {"message": "Unprocessable"}))
    )
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert "runs" in entry.runtime_data.actions.errors
    assert entry.runtime_data.profile.last_update_success


SETUP_GROUPS = frozenset({"profile.calendar", "profile.current", "profile.social"})


class _GatedRoutingSession(_RoutingSession):
    """Answer like ``_RoutingSession`` but hold every group outside the setup."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        response = super().request(method, url, **kwargs)
        if current_group.get() in SETUP_GROUPS:
            return response
        return _GatedResponse(response.body, self.gate)


class _GatedResponse(FakeResponse):
    """A response that waits until the test opens its gate."""

    def __init__(self, body: Any, gate: asyncio.Event) -> None:
        super().__init__(body=body)
        self._gate = gate

    async def __aenter__(self) -> FakeResponse:
        await self._gate.wait()
        return await super().__aenter__()


async def test_setup_does_not_wait_for_background_groups(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    session = _GatedRoutingSession()
    patch_session(session)
    entry = _entry(3)
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.github_pulse._repository_groups",
            return_value=REPOSITORY_GROUPS,
        ),
        patch(
            "custom_components.github_pulse._profile_groups",
            return_value=PROFILE_GROUPS,
        ),
    ):
        async with asyncio.timeout(5):
            assert await hass.config_entries.async_setup(entry.entry_id)

        assert entry.state is ConfigEntryState.LOADED
        data = entry.runtime_data
        assert set(data.profile.data) == {"calendar", "current", "social"}
        assert data.repositories.data == {}
        assert data.actions.data == {}

        session.gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert {"history", "languages", "search", "rhythm", "wip"} <= set(data.profile.data)
    assert set(data.repositories.data) == {"overview", "traffic", "downloads"}
    assert set(data.actions.data) == {"runs"}


HEAVY_GROUPS = frozenset(
    {"repositories.traffic", "repositories.downloads", "actions.runs"}
)
LIGHT_GROUPS = ("profile.search", "profile.rhythm", "profile.wip")


class _LightGroupSession(_RoutingSession):
    """Hold or reject the requests of one group and record who sent requests."""

    def __init__(self, group: str, *, reject: bool = False) -> None:
        super().__init__()
        self.requested: set[str | None] = set()
        self.gate = asyncio.Event()
        self._group = group
        self._reject = reject

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        response = super().request(method, url, **kwargs)
        self.requested.add(current_group.get())
        if current_group.get() != self._group:
            return response
        if self._reject:
            return FakeResponse(422, {"message": "Unprocessable"})
        return _GatedResponse(response.body, self.gate)


@pytest.fixture
def _every_group() -> Iterator[None]:
    """Fetch every group, as if all sensors were enabled."""
    with (
        patch(
            "custom_components.github_pulse._repository_groups",
            return_value=REPOSITORY_GROUPS,
        ),
        patch(
            "custom_components.github_pulse._profile_groups",
            return_value=PROFILE_GROUPS,
        ),
    ):
        yield


@pytest.mark.usefixtures("_every_group")
@pytest.mark.parametrize("group", [*LIGHT_GROUPS, "repositories.overview"])
async def test_heavy_groups_wait_for_every_light_group(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None], group: str
) -> None:
    """The held group leaves request slots free, so only the order holds the rest."""
    session = _LightGroupSession(group)
    patch_session(session)
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(500):
        await asyncio.sleep(0)

    assert {*LIGHT_GROUPS, "repositories.overview"} <= session.requested
    assert not HEAVY_GROUPS & session.requested

    session.gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert session.requested >= HEAVY_GROUPS


@pytest.mark.usefixtures("_every_group")
@pytest.mark.parametrize("group", [*LIGHT_GROUPS, "repositories.overview"])
async def test_a_failing_light_group_does_not_stop_the_heavy_groups(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None], group: str
) -> None:
    patch_session(_LightGroupSession(group, reject=True))
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    data = entry.runtime_data
    kind, name = group.split(".")
    failed = data.profile if kind == "profile" else data.repositories
    assert name in failed.errors
    assert {"traffic", "downloads"} <= set(data.repositories.data)
    assert set(data.actions.data) == {"runs"}


@pytest.mark.usefixtures("_every_group")
async def test_heavy_groups_load_without_the_profile_module(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(_RoutingSession())
    entry = _entry(3, modules=["repositories"])
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert set(entry.runtime_data.repositories.data) == {"overview"}
    await hass.async_block_till_done(wait_background_tasks=True)

    data = entry.runtime_data
    assert set(data.repositories.data) == {"overview", "traffic", "downloads"}
    assert set(data.actions.data) == {"runs"}


async def test_a_failing_overview_keeps_the_entry_loaded(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(
        _FailingActionsSession(
            FakeResponse(200, {"workflow_runs": []}),
            overview=FakeResponse(200, {"errors": [{"type": "SOMETHING"}]}),
        )
    )
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert "overview" in entry.runtime_data.repositories.errors


class _GraphQLOutageSession(_RoutingSession):
    """Answer every GraphQL query with an error, as during a GitHub outage."""

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        if kwargs.get("json"):
            return FakeResponse(200, {"errors": [{"type": "SOMETHING"}]})
        return super().request(method, url, **kwargs)


async def test_a_github_outage_still_retries_setup(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(_GraphQLOutageSession())
    entry = _entry(3)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_logs_the_duration_of_each_step(
    hass: HomeAssistant,
    patch_session: Callable[[FakeSession], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    patch_session(_RoutingSession())
    entry = _entry(3)
    entry.add_to_hass(hass)

    with caplog.at_level(logging.DEBUG, logger="custom_components.github_pulse"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    line = next(r.getMessage() for r in caplog.records if "Setup of entry" in r.message)
    assert re.search(
        r"first refreshes \d+\.\d\d s, events \d+\.\d\d s, platforms \d+\.\d\d s", line
    )
