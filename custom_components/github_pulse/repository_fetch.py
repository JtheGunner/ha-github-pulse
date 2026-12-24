"""Fetch tracked repositories with one batched GraphQL request."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from http import HTTPStatus
from typing import Any
from zoneinfo import ZoneInfo

from .analytics.periods import (
    DateRange,
    like_for_like_previous_month,
    like_for_like_previous_year,
    month_to_date,
    to_utc_window,
)
from .api import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbiddenError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubTransportError,
)
from .const import LOGGER

VISIBILITIES = ["public", "private", "internal"]
BATCH_SIZE = 5
TIMEOUT_STATUSES = frozenset(
    {HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT}
)
COMMIT_PAGE = 100
_TIME = "%Y-%m-%dT%H:%M:%SZ"

_FIELDS = """
  nameWithOwner stargazerCount forkCount isArchived visibility pushedAt
  watchers { totalCount }
  issues(states: OPEN) { totalCount }
  pullRequests(states: OPEN) { totalCount }
  defaultBranchRef {
    name
    target {
      ... on Commit {
        committedDate statusCheckRollup { state }
        %(history)s
      }
    }
  }
  latestRelease {
    tagName name url publishedAt isPrerelease
    releaseAssets(first: 100) { nodes { downloadCount } }
  }
"""


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """The latest published release of a repository."""

    tag: str
    name: str | None
    url: str
    published_at: datetime | None
    prerelease: bool
    downloads: int


@dataclass(frozen=True, slots=True)
class RepositoryActivity:
    """Commit activity of a repository on its default branch, all authors.

    The comparison counts cover the same number of days as ``elapsed_days``, so
    a partial month is never compared with a full one.
    """

    commits_this_month: int
    commits_previous_month: int
    commits_previous_year: int
    active_days: int
    elapsed_days: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class RepositorySnapshot:
    """The state of one tracked repository."""

    full_name: str
    stars: int
    forks: int
    watchers: int
    open_issues: int
    open_pull_requests: int
    archived: bool
    pushed_at: datetime | None
    default_branch: str | None
    last_commit_at: datetime | None
    ci_state: str | None
    latest_release: ReleaseInfo | None
    activity: RepositoryActivity | None = None
    pull_requests_this_month: int | None = None
    issues_this_month: int | None = None
    visibility: str | None = None


def _history(alias: str, rng: DateRange, zone: ZoneInfo, *, nodes: bool) -> str:
    start, end = to_utc_window(rng, zone)
    window = f'since: "{start:{_TIME}}", until: "{end:{_TIME}}"'
    selection = "totalCount nodes { committedDate }" if nodes else "totalCount"
    first = f", first: {COMMIT_PAGE}" if nodes else ""
    return f"{alias}: history({window}{first}) {{ {selection} }}"


def _history_fields(today: date, zone: ZoneInfo) -> str:
    return " ".join(
        [
            _history("thisMonth", month_to_date(today), zone, nodes=True),
            _history(
                "previousMonth", like_for_like_previous_month(today), zone, nodes=False
            ),
            _history(
                "previousYear", like_for_like_previous_year(today), zone, nodes=False
            ),
        ]
    )


def _creation_queries(full_name: str, today: date, zone: ZoneInfo) -> tuple[str, str]:
    """Return the search strings for pull requests and issues created this month."""
    start, end = to_utc_window(month_to_date(today), zone)
    created = f"created:{start:{_TIME}}..{end:{_TIME}}"
    return (
        f"repo:{full_name} is:pr {created}",
        f"repo:{full_name} is:issue {created}",
    )


def build_query(
    repositories: Sequence[str], today: date, zone: ZoneInfo
) -> tuple[str, dict[str, str]]:
    """Return one query with a ``repository`` alias per name, plus its variables.

    ``today`` and ``zone`` set the commit windows (see :class:`RepositoryActivity`)
    and the month of the pull request and issue counts. Those counts are
    ``search`` aliases of the same request, so they cost GraphQL points but no
    extra request.
    """
    fields = _FIELDS % {"history": _history_fields(today, zone)}
    declarations: list[str] = []
    selections: list[str] = []
    variables: dict[str, str] = {}
    for index, full_name in enumerate(repositories):
        owner, name = full_name.split("/")
        declarations += [f"$o{index}: String!", f"$n{index}: String!"]
        variables[f"o{index}"], variables[f"n{index}"] = owner, name
        pulls, issues = _creation_queries(full_name, today, zone)
        declarations += [f"$p{index}: String!", f"$i{index}: String!"]
        variables[f"p{index}"], variables[f"i{index}"] = pulls, issues
        selections += [
            f"r{index}: repository(owner: $o{index}, name: $n{index}) {{ {fields} }}",
            f"p{index}: search(query: $p{index}, type: ISSUE, first: 1) "
            "{ issueCount }",
            f"i{index}: search(query: $i{index}, type: ISSUE, first: 1) "
            "{ issueCount }",
        ]
    return f"query({', '.join(declarations)}) {{ {' '.join(selections)} }}", variables


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _release(raw: dict[str, Any] | None) -> ReleaseInfo | None:
    if raw is None:
        return None
    assets = raw.get("releaseAssets", {}).get("nodes") or []
    return ReleaseInfo(
        tag=raw["tagName"],
        name=raw.get("name"),
        url=raw["url"],
        published_at=_time(raw.get("publishedAt")),
        prerelease=bool(raw.get("isPrerelease")),
        downloads=sum(asset["downloadCount"] for asset in assets),
    )


def _activity(
    commit: dict[str, Any], today: date, zone: ZoneInfo
) -> RepositoryActivity | None:
    this_month = commit.get("thisMonth")
    if this_month is None:
        return None
    nodes = this_month["nodes"]
    days = {
        datetime.fromisoformat(node["committedDate"]).astimezone(zone).date()
        for node in nodes
    }
    return RepositoryActivity(
        commits_this_month=this_month["totalCount"],
        commits_previous_month=commit["previousMonth"]["totalCount"],
        commits_previous_year=commit["previousYear"]["totalCount"],
        active_days=len(days),
        elapsed_days=today.day,
        truncated=this_month["totalCount"] > len(nodes),
    )


def _issue_count(raw: dict[str, Any] | None) -> int | None:
    return None if raw is None else raw["issueCount"]


def _visibility(raw: str | None) -> str | None:
    value = (raw or "").lower()
    return value if value in VISIBILITIES else None


def parse_snapshot(
    raw: dict[str, Any],
    today: date,
    zone: ZoneInfo,
    *,
    pull_requests: dict[str, Any] | None = None,
    issues: dict[str, Any] | None = None,
) -> RepositorySnapshot:
    """Turn one repository object of the response into a snapshot.

    ``pull_requests`` and ``issues`` are the matching ``search`` results.
    """
    branch = raw.get("defaultBranchRef") or {}
    commit = branch.get("target") or {}
    rollup = commit.get("statusCheckRollup") or {}
    return RepositorySnapshot(
        full_name=raw["nameWithOwner"],
        stars=raw["stargazerCount"],
        forks=raw["forkCount"],
        watchers=raw["watchers"]["totalCount"],
        open_issues=raw["issues"]["totalCount"],
        open_pull_requests=raw["pullRequests"]["totalCount"],
        archived=bool(raw["isArchived"]),
        pushed_at=_time(raw.get("pushedAt")),
        default_branch=branch.get("name"),
        last_commit_at=_time(commit.get("committedDate")),
        ci_state=rollup.get("state"),
        latest_release=_release(raw.get("latestRelease")),
        visibility=_visibility(raw.get("visibility")),
        activity=_activity(commit, today, zone),
        pull_requests_this_month=_issue_count(pull_requests),
        issues_this_month=_issue_count(issues),
    )


async def fetch_snapshots(
    client: GitHubClient,
    repositories: Sequence[str],
    *,
    today: date,
    zone: ZoneInfo,
    previous: Mapping[str, RepositorySnapshot | None] | None = None,
) -> dict[str, RepositorySnapshot | None]:
    """Fetch every repository; one that cannot be read maps to ``None``.

    Up to ``BATCH_SIZE`` names share one request, and the batches are sent side
    by side. A batch that GitHub cannot answer in time (a 502/503/504 or a
    network error) is halved and sent again instead of being repeated whole,
    down to single repositories, which keep the client's normal retries.

    A repository that still fails falls back to its ``previous`` snapshot, so
    the others stay intact. Authentication, permission and rate-limit errors
    abort the whole fetch, and so does a failure of every repository.
    """
    batches = [
        repositories[start : start + BATCH_SIZE]
        for start in range(0, len(repositories), BATCH_SIZE)
    ]
    outcomes = await asyncio.gather(
        *(_fetch_batch(client, batch, today, zone) for batch in batches)
    )
    result: dict[str, RepositorySnapshot | None] = {}
    failures: list[GitHubError] = []
    for outcome in outcomes:
        for full_name, value in outcome.items():
            if isinstance(value, GitHubError):
                failures.append(value)
                result[full_name] = (previous or {}).get(full_name)
            else:
                result[full_name] = value
    if failures and len(failures) == len(repositories):
        raise failures[0]
    return result


type _BatchOutcome = dict[str, RepositorySnapshot | GitHubError | None]


async def _fetch_batch(
    client: GitHubClient, batch: Sequence[str], today: date, zone: ZoneInfo
) -> _BatchOutcome:
    """Fetch one batch; map each repository to its snapshot or its error.

    A batch of several repositories is sent without transient retries: when it
    times out, its halves are fetched instead. Authentication, permission and
    rate-limit errors propagate.
    """
    query, variables = build_query(batch, today, zone)
    single = len(batch) == 1
    try:
        response = await client.graphql(query, variables, retry_transient=single)
    except GitHubAuthError, GitHubForbiddenError, GitHubRateLimitError:
        raise
    except GitHubError as err:
        if not single and _is_transient(err):
            LOGGER.debug(
                "Repository batch of %d starting with %s failed (%s); halving",
                len(batch),
                batch[0],
                err,
            )
            middle = len(batch) // 2
            halves = await asyncio.gather(
                _fetch_batch(client, batch[:middle], today, zone),
                _fetch_batch(client, batch[middle:], today, zone),
            )
            return {**halves[0], **halves[1]}
        LOGGER.debug("Repository batch starting with %s failed: %s", batch[0], err)
        return dict.fromkeys(batch, err)
    return {
        full_name: None
        if (raw := response.data.get(f"r{index}")) is None
        else parse_snapshot(
            raw,
            today,
            zone,
            pull_requests=response.data.get(f"p{index}"),
            issues=response.data.get(f"i{index}"),
        )
        for index, full_name in enumerate(batch)
    }


def _is_transient(error: GitHubError) -> bool:
    """Return whether an error may go away with a smaller query."""
    return isinstance(error, GitHubTransportError) or error.status in TIMEOUT_STATUSES


async def fetch_total_downloads(client: GitHubClient, full_name: str) -> int | None:
    """Sum the download counts of every release asset (REST, ETag cached).

    ``None`` when the token cannot read the repository, so one renamed or
    removed repository does not fail the downloads of all others.
    """
    try:
        releases = await client.rest_get_pages(
            f"/repos/{full_name}/releases", {"per_page": "100"}
        )
    except GitHubForbiddenError, GitHubNotFoundError:
        return None
    return sum(
        int(asset["download_count"])
        for release in releases
        for asset in release.get("assets", [])
    )
