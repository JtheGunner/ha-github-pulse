"""Tests for the request counters of the GitHub client."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from custom_components.github_pulse.api import (
    GitHubClient,
    GitHubTransportError,
    RequestStats,
    current_group,
)

from tests.fake_http import FakeResponse, FakeSession, transport_failure


async def _no_sleep(_: float) -> None:
    return None


def _client(*responses: FakeResponse) -> GitHubClient:
    return GitHubClient(FakeSession(*responses), "token", sleep=_no_sleep)  # type: ignore[arg-type]


async def test_counts_each_exchange_including_retries() -> None:
    client = _client(FakeResponse(502), FakeResponse(200, {"ok": True}))

    await client.rest_get("/repos/o/r")

    assert client.stats.total == 2


async def test_in_flight_returns_to_zero_after_transport_error() -> None:
    client = GitHubClient(
        FakeSession(*(transport_failure() for _ in range(4))),  # type: ignore[arg-type]
        "token",
        sleep=_no_sleep,
    )

    with pytest.raises(GitHubTransportError):
        await client.rest_get("/repos/o/r")

    assert client.stats.total == 4
    assert client.stats.in_flight == 0


async def test_requests_are_attributed_to_the_current_group() -> None:
    client = _client(FakeResponse(200, {}), FakeResponse(200, {}))

    async def fetch(group: str) -> None:
        current_group.set(group)
        await client.rest_get(f"/{group}")

    await asyncio.gather(fetch("traffic"), fetch("downloads"))

    assert client.stats.per_group == {"traffic": 1, "downloads": 1}


async def test_request_outside_a_group_counts_only_in_total() -> None:
    client = _client(FakeResponse(200, {}))

    await client.rest_get("/user")

    assert client.stats.total == 1
    assert client.stats.per_group == {}


async def test_peak_tracks_concurrent_requests() -> None:
    stats = RequestStats()
    release = asyncio.Event()

    async def request() -> None:
        with stats.track():
            await release.wait()

    tasks = [asyncio.create_task(request()) for _ in range(3)]
    await asyncio.sleep(0)
    assert stats.in_flight == 3
    release.set()
    await asyncio.gather(*tasks)

    assert stats.in_flight == 0
    assert stats.peak_in_flight == 3


def test_as_dict_is_serialisable() -> None:
    stats = RequestStats()
    token = current_group.set("overview")
    try:
        with stats.track():
            pass
    finally:
        current_group.reset(token)

    result: dict[str, Any] = stats.as_dict()

    assert result == {"total": 1, "peak_in_flight": 1, "per_group": {"overview": 1}}
