"""Tests for the concurrency cap and the shared Retry-After pause of the client."""

from __future__ import annotations

import asyncio
from typing import Any

from custom_components.github_pulse.api import GitHubClient
from custom_components.github_pulse.api.client import MAX_CONCURRENT_REQUESTS

from tests.fake_http import FakeResponse, FakeSession


class _GatedResponse(FakeResponse):
    """A response that stays open until the gate opens."""

    def __init__(self, gate: asyncio.Event, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._gate = gate

    async def __aenter__(self) -> FakeResponse:
        await self._gate.wait()
        return await super().__aenter__()


class _GatedSession(FakeSession):
    """Hold every request open until ``gate`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append(url)  # type: ignore[arg-type]
        return _GatedResponse(self.gate, status=200, body={})


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_concurrent_requests_are_capped() -> None:
    session = _GatedSession()
    client = GitHubClient(session, "token")  # type: ignore[arg-type]

    tasks = [asyncio.create_task(client.rest_get(f"/r/{i}")) for i in range(20)]
    await _settle()

    assert MAX_CONCURRENT_REQUESTS == 8
    assert client.stats.in_flight == MAX_CONCURRENT_REQUESTS
    session.gate.set()
    await asyncio.gather(*tasks)
    assert client.stats.total == 20
    assert client.stats.peak_in_flight == MAX_CONCURRENT_REQUESTS


async def test_backoff_does_not_hold_a_slot() -> None:
    backoff_started = asyncio.Event()
    release_backoff = asyncio.Event()

    async def sleep(_: float) -> None:
        backoff_started.set()
        await release_backoff.wait()

    session = FakeSession(
        FakeResponse(502), FakeResponse(200, {"b": 1}), FakeResponse(200, {"a": 1})
    )
    client = GitHubClient(session, "token", sleep=sleep, max_concurrent=1)  # type: ignore[arg-type]

    first = asyncio.create_task(client.rest_get("/a"))
    await backoff_started.wait()
    second = await asyncio.wait_for(client.rest_get("/b"), timeout=1)

    assert second.data == {"b": 1}
    release_backoff.set()
    assert (await first).data == {"a": 1}


async def test_retry_after_pauses_other_requests() -> None:
    now = 1000.0
    delays: list[float] = []
    second_may_start = asyncio.Event()
    both_paused = asyncio.Event()

    async def sleep(delay: float) -> None:
        nonlocal now
        delays.append(delay)
        if len(delays) == 1:
            second_may_start.set()
            await both_paused.wait()
        else:
            both_paused.set()
        now = max(now, 1000.0 + delay)

    session = FakeSession(
        FakeResponse(403, {"message": "secondary rate limit"}, {"Retry-After": "7"}),
        FakeResponse(200, {"ok": True}),
        FakeResponse(200, {"ok": True}),
    )
    client = GitHubClient(session, "token", sleep=sleep, clock=lambda: now)  # type: ignore[arg-type]

    first = asyncio.create_task(client.rest_get("/first"))
    await second_may_start.wait()
    second = await client.rest_get("/second")

    assert second.data == {"ok": True}
    assert (await first).data == {"ok": True}
    assert delays == [7.0, 7.0]


async def test_queued_request_waits_for_a_pause_set_while_it_queued() -> None:
    now = 1000.0
    gate = asyncio.Event()
    sent: list[tuple[str, float]] = []

    async def sleep(delay: float) -> None:
        nonlocal now
        await asyncio.sleep(0)
        now += delay

    class _Session(FakeSession):
        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            sent.append((url, now))
            if url.endswith("/first") and len(sent) == 1:
                return _GatedResponse(
                    gate,
                    status=403,
                    body={"message": "secondary rate limit"},
                    headers={"Retry-After": "7"},
                )
            return FakeResponse(200, {"ok": True})

    client = GitHubClient(
        _Session(),  # type: ignore[arg-type]
        "token",
        sleep=sleep,
        clock=lambda: now,
        max_concurrent=1,
    )

    first = asyncio.create_task(client.rest_get("/first"))
    await _settle()
    second = asyncio.create_task(client.rest_get("/second"))
    await _settle()
    gate.set()
    await asyncio.gather(first, second)

    second_sent_at = next(at for url, at in sent if url.endswith("/second"))
    assert second_sent_at >= 1007.0
