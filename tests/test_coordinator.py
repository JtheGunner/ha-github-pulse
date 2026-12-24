"""Tests for the base coordinator."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import Any

import pytest
from custom_components.github_pulse.api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbiddenError,
    GitHubRateLimitError,
    GitHubTransportError,
)
from custom_components.github_pulse.const import (
    CONF_MODULES,
    CONF_OWNER,
    CONF_TOKEN_TYPE,
    DOMAIN,
)
from custom_components.github_pulse.coordinator import (
    GROUP_TIMEOUT,
    SLOWDOWN_FACTOR,
    GitHubPulseCoordinator,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.fake_http import FakeSession

INTERVAL = timedelta(minutes=15)


async def _entry(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> MockConfigEntry:
    patch_session(FakeSession())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="octocat",
        data={
            CONF_ACCESS_TOKEN: "token",
            CONF_OWNER: "octocat",
            CONF_TOKEN_TYPE: "classic",
            CONF_MODULES: ["profile"],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


def _coordinator(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    groups: dict[str, Any],
    active: set[str],
) -> GitHubPulseCoordinator:
    client: GitHubClient = entry.runtime_data.client
    return GitHubPulseCoordinator(
        hass,
        entry,
        name="test",
        client=client,
        update_interval=INTERVAL,
        groups=groups,
        active_groups=active,
    )


def _value(result: Any) -> Any:
    async def fetch() -> Any:
        return result

    return fetch


def _failing(error: Exception) -> Any:
    async def fetch() -> Any:
        raise error

    return fetch


async def test_only_active_groups_are_fetched(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {"a": _value(1), "b": _value(2)},
        {"a", "unknown"},
    )

    data = await coordinator._async_update_data()

    assert data == {"a": 1}
    assert coordinator.active_groups == {"a"}


async def test_a_failed_group_keeps_its_last_good_value(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    broken = False

    async def flaky() -> int:
        if broken:
            raise GitHubTransportError("down")
        return 2

    coordinator = _coordinator(hass, entry, {"a": _value(1), "b": flaky}, {"a", "b"})
    coordinator.data = await coordinator._async_update_data()

    broken = True
    data = await coordinator._async_update_data()

    assert data == {"a": 1, "b": 2}
    assert "b" in coordinator.errors


async def test_update_fails_when_every_group_failed(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass, entry, {"a": _failing(GitHubTransportError("down"))}, {"a"}
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_auth_error_starts_reauthentication(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {"a": _value(1), "b": _failing(GitHubAuthError("bad credentials"))},
        {"a", "b"},
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_polling_slows_down_while_the_budget_is_low(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(hass, entry, {"a": _value(1)}, {"a"})

    entry.runtime_data.client.budget.update_from_headers(
        {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "1",
            "X-RateLimit-Reset": "99999999999",
            "X-RateLimit-Resource": "graphql",
        }
    )
    await coordinator._async_update_data()
    assert coordinator.update_interval == INTERVAL * SLOWDOWN_FACTOR

    entry.runtime_data.client.budget.update_from_headers(
        {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "4999",
            "X-RateLimit-Reset": "99999999999",
            "X-RateLimit-Resource": "graphql",
        }
    )
    await coordinator._async_update_data()
    assert coordinator.update_interval == INTERVAL


def _issue_ids(hass: HomeAssistant) -> set[str]:
    return {
        issue_id for domain, issue_id in ir.async_get(hass).issues if domain == DOMAIN
    }


async def test_rate_limit_failure_raises_a_repair_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {
            "a": _value(1),
            "b": _failing(GitHubRateLimitError("limit", reset_at=1893456000.0)),
        },
        {"a", "b"},
    )

    await coordinator._async_update_data()

    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{entry.entry_id}_test_b_rate_limited"
    )
    assert issue is not None
    assert issue.translation_key == "rate_limited"
    assert issue.is_fixable is False
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["group"] == "b"
    assert issue.translation_placeholders["reset"][:4] in {"2029", "2030"}


async def test_rate_limit_without_reset_time_still_raises_an_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass, entry, {"a": _failing(GitHubRateLimitError("limit"))}, {"a"}
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert f"{entry.entry_id}_test_a_rate_limited" in _issue_ids(hass)


async def test_forbidden_failure_raises_a_repair_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {"a": _value(1), "b": _failing(GitHubForbiddenError("no scope"))},
        {"a", "b"},
    )

    await coordinator._async_update_data()

    assert f"{entry.entry_id}_test_b_forbidden" in _issue_ids(hass)


async def test_other_failures_raise_no_repair_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {"a": _value(1), "b": _failing(GitHubError("odd", status=418))},
        {"a", "b"},
    )

    for _ in range(3):
        await coordinator._async_update_data()

    assert _issue_ids(hass) == set()


@pytest.mark.parametrize(
    "error",
    [GitHubTransportError("down"), GitHubError("bad gateway", status=502)],
)
async def test_a_repeated_outage_raises_a_repair_issue(
    hass: HomeAssistant,
    patch_session: Callable[[FakeSession], None],
    error: GitHubError,
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass, entry, {"a": _value(1), "b": _failing(error)}, {"a", "b"}
    )
    issue_id = f"{entry.entry_id}_test_b_unavailable"

    await coordinator._async_update_data()
    assert issue_id not in _issue_ids(hass)

    await coordinator._async_update_data()
    assert issue_id in _issue_ids(hass)


async def test_a_single_outage_between_successes_raises_no_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    down = False

    async def flaky() -> int:
        if down:
            raise GitHubTransportError("down")
        return 2

    coordinator = _coordinator(hass, entry, {"a": _value(1), "b": flaky}, {"a", "b"})
    for state in (True, False, True, False):
        down = state
        await coordinator._async_update_data()

    assert _issue_ids(hass) == set()


async def test_an_outage_issue_clears_after_a_successful_refresh(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    down = True

    async def flaky() -> int:
        if down:
            raise GitHubTransportError("down")
        return 2

    coordinator = _coordinator(hass, entry, {"a": _value(1), "b": flaky}, {"a", "b"})
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert _issue_ids(hass)

    down = False
    await coordinator._async_update_data()

    assert _issue_ids(hass) == set()


async def test_repair_issue_clears_after_a_successful_refresh(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    limited = True

    async def flaky() -> int:
        if limited:
            raise GitHubRateLimitError("limit")
        return 2

    coordinator = _coordinator(hass, entry, {"a": _value(1), "b": flaky}, {"a", "b"})
    await coordinator._async_update_data()
    assert f"{entry.entry_id}_test_b_rate_limited" in _issue_ids(hass)

    limited = False
    await coordinator._async_update_data()

    assert _issue_ids(hass) == set()


async def test_switching_error_kind_replaces_the_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    error: GitHubRateLimitError | GitHubForbiddenError = GitHubRateLimitError("limit")

    async def flaky() -> int:
        raise error

    coordinator = _coordinator(hass, entry, {"a": _value(1), "b": flaky}, {"a", "b"})
    await coordinator._async_update_data()
    error = GitHubForbiddenError("no scope")
    await coordinator._async_update_data()

    assert _issue_ids(hass) == {f"{entry.entry_id}_test_b_forbidden"}


async def test_unloading_the_entry_removes_its_repair_issues(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _coordinator(
        hass,
        entry,
        {"a": _value(1), "b": _failing(GitHubRateLimitError("limit"))},
        {"a", "b"},
    )
    await coordinator._async_update_data()
    assert _issue_ids(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert _issue_ids(hass) == set()


def test_entry_state_import_is_used() -> None:
    assert ConfigEntryState.LOADED


def _requests(
    client: GitHubClient, count: int, *, error: GitHubError | None = None
) -> Callable[[], Coroutine[Any, Any, int]]:
    async def fetch() -> int:
        for _ in range(count):
            with client.stats.track():
                pass
        if error is not None:
            raise error
        return count

    return fetch


async def test_timings_record_duration_and_requests_per_group(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    client: GitHubClient = entry.runtime_data.client
    coordinator = _coordinator(
        hass,
        entry,
        {"one": _requests(client, 1), "three": _requests(client, 3)},
        {"one", "three"},
    )

    await coordinator.async_refresh()

    assert coordinator.timings["one"].requests == 1
    assert coordinator.timings["three"].requests == 3
    assert coordinator.timings["three"].success is True
    assert coordinator.timings["three"].duration >= 0


async def test_failed_group_records_unsuccessful_timing(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    client: GitHubClient = entry.runtime_data.client
    coordinator = _coordinator(
        hass,
        entry,
        {
            "ok": _requests(client, 1),
            "broken": _requests(client, 2, error=GitHubError("boom", status=422)),
        },
        {"ok", "broken"},
    )

    await coordinator.async_refresh()

    assert coordinator.timings["broken"].success is False
    assert coordinator.timings["broken"].requests == 2
    assert coordinator.timings["ok"].success is True


async def test_group_timing_is_logged_at_debug(
    hass: HomeAssistant,
    patch_session: Callable[[FakeSession], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = await _entry(hass, patch_session)
    client: GitHubClient = entry.runtime_data.client
    coordinator = _coordinator(hass, entry, {"one": _requests(client, 2)}, {"one"})
    caplog.set_level("DEBUG", logger="custom_components.github_pulse")

    await coordinator.async_refresh()

    assert "Group one of test took" in caplog.text
    assert "2 requests" in caplog.text


async def test_entry_setup_duration_is_logged_at_debug(
    hass: HomeAssistant,
    patch_session: Callable[[FakeSession], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger="custom_components.github_pulse")

    entry = await _entry(hass, patch_session)

    assert f"Setup of entry {entry.entry_id} took" in caplog.text
    assert "requests (peak" in caplog.text


def _hanging(release: asyncio.Event) -> Any:
    async def fetch() -> Any:
        await release.wait()
        return "late"

    return fetch


def _timed_coordinator(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    groups: dict[str, Any],
) -> GitHubPulseCoordinator:
    return GitHubPulseCoordinator(
        hass,
        entry,
        name="test",
        client=entry.runtime_data.client,
        update_interval=INTERVAL,
        groups=groups,
        active_groups=set(groups),
        group_timeout=0.05,
    )


def test_a_group_may_take_up_to_three_minutes() -> None:
    assert GROUP_TIMEOUT == 180


async def test_a_group_that_takes_too_long_keeps_its_last_value(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    release = asyncio.Event()
    slow = False

    async def sometimes_slow() -> int:
        if slow:
            await release.wait()
        return 2

    coordinator = _timed_coordinator(hass, entry, {"a": _value(1), "b": sometimes_slow})
    coordinator.data = await coordinator._async_update_data()

    slow = True
    data = await coordinator._async_update_data()

    assert data == {"a": 1, "b": 2}
    assert "timed out" in coordinator.errors["b"]
    assert "a" not in coordinator.errors
    assert coordinator.timings["b"].success is False
    release.set()


async def test_a_group_timeout_counts_as_an_outage(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    release = asyncio.Event()
    coordinator = _timed_coordinator(
        hass, entry, {"a": _value(1), "b": _hanging(release)}
    )
    issue_id = f"{entry.entry_id}_test_b_unavailable"

    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert issue_id in _issue_ids(hass)
    release.set()


async def test_every_group_timing_out_fails_the_update(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    release = asyncio.Event()
    coordinator = _timed_coordinator(hass, entry, {"a": _hanging(release)})

    with pytest.raises(UpdateFailed, match="timed out"):
        await coordinator._async_update_data()
    release.set()


async def test_a_group_within_its_timeout_is_unaffected(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _timed_coordinator(hass, entry, {"a": _value(1)})

    data = await coordinator._async_update_data()

    assert data == {"a": 1}
    assert coordinator.errors == {}


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta.total_seconds()


class _Counter:
    """A group fetcher that counts its calls and can be told to fail."""

    def __init__(self, value: Any = "v") -> None:
        self.calls = 0
        self.value = value
        self.error: Exception | None = None

    async def __call__(self) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return f"{self.value}{self.calls}"


def _scheduled(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    groups: dict[str, Any],
    *,
    clock: _Clock,
    intervals: dict[str, timedelta] | None = None,
    background: set[str] | None = None,
    heavy: set[str] | None = None,
) -> GitHubPulseCoordinator:
    return GitHubPulseCoordinator(
        hass,
        entry,
        name="test",
        client=entry.runtime_data.client,
        update_interval=INTERVAL,
        groups=groups,
        active_groups=set(groups),
        group_intervals=intervals or {},
        background_groups=background or set(),
        heavy_groups=heavy or set(),
        clock=clock,
    )


HOURLY = {"slow": timedelta(hours=1)}


async def test_a_group_is_skipped_while_its_last_success_is_recent(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    clock, fast, slow = _Clock(), _Counter(), _Counter()
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "slow": slow}, clock=clock, intervals=HOURLY
    )
    coordinator.data = await coordinator._async_update_data()

    clock.advance(INTERVAL)
    data = await coordinator._async_update_data()

    assert (fast.calls, slow.calls) == (2, 1)
    assert data == {"fast": "v2", "slow": "v1"}


async def test_a_group_is_fetched_again_once_its_interval_has_passed(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    clock, slow = _Clock(), _Counter()
    coordinator = _scheduled(hass, entry, {"slow": slow}, clock=clock, intervals=HOURLY)
    coordinator.data = await coordinator._async_update_data()

    for _ in range(4):  # polled every 15 minutes, with a little jitter
        clock.advance(INTERVAL - timedelta(seconds=2))
        coordinator.data = await coordinator._async_update_data()

    assert slow.calls == 2
    assert coordinator.data == {"slow": "v2"}


async def test_a_failed_group_is_retried_on_the_next_refresh(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    clock, fast, slow = _Clock(), _Counter(), _Counter()
    slow.error = GitHubTransportError("down")
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "slow": slow}, clock=clock, intervals=HOURLY
    )
    coordinator.data = await coordinator._async_update_data()

    slow.error = None
    clock.advance(INTERVAL)
    data = await coordinator._async_update_data()

    assert slow.calls == 2
    assert data["slow"] == "v2"
    assert "slow" not in coordinator.errors


async def test_groups_left_out_of_a_refresh_keep_their_error_and_issue(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    limited, fine, rare = _Counter(), _Counter(), _Counter()
    limited.error = GitHubRateLimitError("limit")
    coordinator = _scheduled(
        hass,
        entry,
        {"limited": limited, "fine": fine, "rare": rare},
        clock=_Clock(),
        background={"rare"},
    )
    await coordinator.async_refresh()

    await coordinator.async_load_background_groups(heavy=False)

    assert limited.calls == 1
    assert "limit" in coordinator.errors["limited"]
    assert f"{entry.entry_id}_test_limited_rate_limited" in _issue_ids(hass)


async def test_a_refresh_with_every_group_skipped_keeps_the_data(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    clock, slow = _Clock(), _Counter()
    coordinator = _scheduled(hass, entry, {"slow": slow}, clock=clock, intervals=HOURLY)
    coordinator.data = await coordinator._async_update_data()

    clock.advance(INTERVAL)
    data = await coordinator._async_update_data()

    assert data == {"slow": "v1"}
    assert slow.calls == 1


async def test_the_first_refresh_leaves_out_background_groups(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    fast, rare = _Counter(), _Counter()
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "rare": rare}, clock=_Clock(), background={"rare"}
    )

    await coordinator.async_refresh()

    assert coordinator.data == {"fast": "v1"}
    assert rare.calls == 0
    assert coordinator.has_background_groups


async def test_loading_background_groups_fetches_only_them(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    fast, rare = _Counter(), _Counter()
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "rare": rare}, clock=_Clock(), background={"rare"}
    )
    await coordinator.async_refresh()

    await coordinator.async_load_background_groups(heavy=False)

    assert coordinator.data == {"fast": "v1", "rare": "v1"}
    assert (fast.calls, rare.calls) == (1, 1)


async def test_heavy_background_groups_load_separately(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    light, heavy = _Counter(), _Counter()
    coordinator = _scheduled(
        hass,
        entry,
        {"light": light, "heavy": heavy},
        clock=_Clock(),
        background={"light", "heavy"},
        heavy={"heavy"},
    )
    await coordinator.async_refresh()

    await coordinator.async_load_background_groups(heavy=False)
    assert coordinator.data == {"light": "v1"}

    await coordinator.async_load_background_groups(heavy=True)
    assert coordinator.data == {"light": "v1", "heavy": "v1"}
    assert (light.calls, heavy.calls) == (1, 1)


async def test_loading_no_background_groups_does_not_refresh(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _scheduled(
        hass, entry, {"rare": _Counter()}, clock=_Clock(), background={"rare"}
    )
    await coordinator.async_refresh()
    updates: list[None] = []
    unsubscribe = coordinator.async_add_listener(lambda: updates.append(None))

    await coordinator.async_load_background_groups(heavy=True)

    unsubscribe()
    assert updates == []


async def test_background_groups_join_later_regular_refreshes(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    fast, rare = _Counter(), _Counter()
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "rare": rare}, clock=_Clock(), background={"rare"}
    )
    await coordinator.async_refresh()

    await coordinator.async_refresh()

    assert coordinator.data == {"fast": "v2", "rare": "v1"}


async def test_a_failing_background_load_keeps_the_coordinator_available(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    fast, rare = _Counter(), _Counter()
    rare.error = GitHubTransportError("down")
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "rare": rare}, clock=_Clock(), background={"rare"}
    )
    await coordinator.async_refresh()

    await coordinator.async_load_background_groups(heavy=False)

    assert coordinator.last_update_success
    assert coordinator.data == {"fast": "v1"}
    assert "rare" in coordinator.errors


async def test_a_coordinator_without_background_groups_says_so(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    coordinator = _scheduled(hass, entry, {"fast": _Counter()}, clock=_Clock())

    assert not coordinator.has_background_groups


async def test_initial_data_fills_the_first_refresh(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    entry = await _entry(hass, patch_session)
    fast, rare = _Counter(), _Counter()
    coordinator = _scheduled(
        hass, entry, {"fast": fast, "rare": rare}, clock=_Clock(), background={"rare"}
    )
    coordinator._initial_data = lambda: {"rare": "stored"}  # type: ignore[method-assign]

    await coordinator.async_refresh()

    assert coordinator.data == {"fast": "v1", "rare": "stored"}
