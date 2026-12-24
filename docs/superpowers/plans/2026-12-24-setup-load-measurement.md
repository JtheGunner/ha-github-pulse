# Setup Load Measurement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make duration, request count and concurrency per data group visible, and pin today's setup load in tests.

**Architecture:** `RequestStats` in `api/` counts requests per group via a `ContextVar` that the base coordinator sets around each group fetch. The coordinator records a `GroupTiming` per group; diagnostics expose both.

**Tech Stack:** Python 3.14, Home Assistant, aiohttp, pytest + pytest-homeassistant-custom-component.

**Spec:** `docs/superpowers/specs/2026-12-24-setup-load-measurement-design.md`

## Global Constraints

- No behaviour change of fetching, polling or setup.
- `api/` keeps no Home Assistant imports.
- Diagnostics never contain the login or the query name; coordinators are keyed `profile`, `repositories`, `actions`, `query_<subentry_id>`.

## Review Focus

- Retries count as separate requests (a 502 then 200 is 2 requests) — test in Task 1.
- A transport error still decrements in-flight — test in Task 1.
- A request outside any group (config flow, services) counts in the total under no group — test in Task 1.
- A failing group still gets a timing with `success=False` — test in Task 2.

---

### Task 1: RequestStats in the client

**Files:**
- Create: `custom_components/github_pulse/api/request_stats.py`
- Modify: `custom_components/github_pulse/api/client.py` (`__init__`, `_send`), `api/__init__.py` exports
- Test: `tests/api/test_request_stats.py`

**Interfaces:**
- Produces: `current_group: ContextVar[str | None]`; `class RequestStats` with `total: int`, `in_flight: int`, `peak_in_flight: int`, `per_group: dict[str, int]`, `track() -> AbstractContextManager` (sync context manager counting one request), `as_dict() -> dict[str, Any]`; `GitHubClient.stats: RequestStats`.

- [ ] Tests: `test_counts_each_exchange_including_retries`, `test_in_flight_returns_to_zero_after_transport_error`, `test_requests_are_attributed_to_the_current_group`, `test_peak_tracks_concurrent_requests`, `test_request_outside_a_group_counts_only_in_total`.
- [ ] Run, see them fail; implement; run, pass; commit `feat: count GitHub requests per data group`.

### Task 2: Group timings in the coordinator, setup duration log

**Files:**
- Modify: `custom_components/github_pulse/coordinator.py` (`_fetch`), `__init__.py` (`async_setup_entry`)
- Test: `tests/test_coordinator.py`

**Interfaces:**
- Consumes: `current_group`, `GitHubClient.stats`.
- Produces: `@dataclass(frozen=True) GroupTiming(duration: float, requests: int, success: bool)`; `GitHubPulseCoordinator.timings: dict[str, GroupTiming]`.

- [ ] Tests: `test_timings_record_duration_and_requests_per_group`, `test_failed_group_records_unsuccessful_timing`, `test_group_timing_is_logged_at_debug`.
- [ ] Implement with `time.monotonic()`; requests = per-group counter delta. Commit `feat: record duration and requests per data group`.

### Task 3: Diagnostics

**Files:**
- Modify: `custom_components/github_pulse/diagnostics.py`
- Test: `tests/test_diagnostics.py`

- [ ] Test `test_diagnostics_report_requests_and_group_timings`: keys `requests.total`, `requests.peak_in_flight`, `coordinators.<kind>.groups.<group>.{duration,requests,success}`; query keyed by subentry id; no login in output.
- [ ] Implement; commit `feat: add request and timing figures to diagnostics`.

### Task 4: Load and reload baseline tests

**Files:**
- Create: `tests/test_setup_load.py`

- [ ] `test_setup_with_45_repositories_baseline`: routing fake (GraphQL by query content, REST by path, `await asyncio.sleep(0)` per request), modules profile+repositories, 45 repositories, Actions on all. Pin the per-group request counts; docstring says HGP-77 changes them.
- [ ] `test_setup_with_every_repository_group_baseline`: same with `_repository_groups` patched to all groups; pin per-group counts and `peak_in_flight > 100`.
- [ ] `tests/test_repository_flow.py::test_adding_several_repositories_reloads_the_entry_once`: submit three repositories through the flow, spy on `async_setup_entry` → 1 call (the multiple-reload suspicion was disproved).
- [ ] Commit `test: pin setup load and reload count as a baseline`.
