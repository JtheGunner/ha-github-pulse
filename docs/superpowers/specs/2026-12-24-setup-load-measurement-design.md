# Setup load measurement (HGP-76)

## Intent

With many tracked repositories (43 in a live install) the integration takes
about 40 s to set up, and much longer when several repositories are added at
once. Before optimising (HGP-77..79) the time and request volume per data
group must be visible, and a test must pin the current behaviour so the
follow-up work can prove its gains.

Non-goals: no behaviour change. Anti-goal: instrumentation that leaks the
account name or query text into diagnostics.

## Approaches

1. **Context variable set by the coordinator, counters in the client**
   (chosen). The coordinator sets a `ContextVar` with the group name before
   running a group fetcher; `asyncio.gather` runs each group in its own task,
   so every request the client sends is attributed to the right group. No
   fetcher signature changes.
2. Pass a counter object through every fetcher. Touches every fetch module;
   rejected as noisy.
3. Count in the fake session only (tests). Gives no visibility in a live
   install; rejected.

## Design

- `api/request_stats.py` (no Home Assistant imports): `RequestStats` counts
  HTTP exchanges (retries included), in-flight requests and the peak of
  in-flight requests, totals and per group. `current_group` is the
  `ContextVar`.
- `GitHubClient` owns a `RequestStats` and records every `_send`.
- `GitHubPulseCoordinator._fetch` sets the group, measures the duration with a
  monotonic clock and stores a `GroupTiming(duration, requests, success)` per
  group in `timings`; a debug line reports each group.
- `async_setup_entry` logs its total duration at debug level.
- Diagnostics add `requests` (total, peak concurrency) and `coordinators`,
  keyed by coordinator kind (`profile`, `repositories`, `actions`,
  `query_<subentry_id>`), never by the user-written query name.
- `tests/test_setup_load.py`: a routing fake session answers 45 repositories
  and yields to the loop per request so concurrency is observable. It pins the
  current request count and that peak concurrency exceeds 100.
- A second load test enables every repository group (traffic, downloads) and
  pins that far more than 100 requests are in flight at once.
- A flow test pins that adding several repositories in one go reloads the
  entry once. The suspicion that every added repository triggers its own
  reload turned out wrong: the flow adds them synchronously and the update
  listener coalesces the changes.

## Left to the builder

Exact log wording, the fake session's routing details.
