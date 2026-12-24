# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [1.9.2] - 2026-12-24

### Changed

- After a start, traffic, release downloads and Actions runs load only once the other background data is in, so the search, rhythm, work-in-progress and repository sensors no longer wait behind them.

## [1.9.1] - 2026-12-24

### Changed

- Setup waits only for the current periods, the contribution calendar, the follower and following counts and custom queries. Repository values and the search, rhythm and work-in-progress sensors now load in the background too, so they are briefly unavailable after a start. Without the Profile module the repository values stay part of setup.
- A failing repository overview no longer delays setup when the Profile module is on; the repository sensors stay unavailable until the next refresh succeeds.
- The debug log of a setup shows how long the first refreshes, the events and the platforms took.

## [1.9.0] - 2026-12-24

### Added

- Diagnostics show, for every data group, how long its last refresh took and how many GitHub requests it sent; the setup duration and request totals are logged at debug level.

### Changed

- Setup is much faster. It loads the profile, repositories, Actions and custom queries side by side and waits only for cheap data. Traffic, downloads, Actions runs and the first fill of the monthly history load in the background right after start, so their sensors are briefly unavailable.
- Repository traffic is fetched at most once an hour and total release downloads once every six hours, whatever the refresh interval.
- At most eight GitHub requests run at once, and a Retry-After from GitHub pauses all of them, which keeps large setups clear of secondary rate limits.
- An invalid token that only the Actions module notices now starts reauthentication right after setup instead of failing it.
- With the long-term statistics import on, the monthly series is written only when it changed.

### Fixed

- A repository the token can no longer read no longer breaks the downloads of every other repository, and a network error for one repository no longer clears the Actions runs of the others.
- Repositories are fetched in batches of five; a batch GitHub cannot answer in time is split in half, and only a repository that fails on its own keeps its previous values.
- Every data group gives up after three minutes and keeps its last values instead of hanging.
- The response cache no longer grows for as long as Home Assistant runs.

## [1.8.0] - 2026-12-19

### Added

- Every release now carries a `github_pulse.zip` asset, so HACS installs from the release and shows a download count.

### Changed

- New logo: a git branch set into a contribution graph.

## [1.7.0] - 2026-12-03

### Added

- A **Visibility** sensor for every tracked repository, on by default, showing whether the repository is public, private or internal. It also appears for repositories you already track.

## [1.6.0] - 2026-11-27

### Added

- A **Repairs** notice when a refresh fails because GitHub's rate limit is used up, the token is refused, or GitHub does not answer properly for two refreshes in a row. It names the affected data group and, for a rate limit, when it resets, and disappears after the next successful refresh.

### Changed

- Every sensor, binary sensor and event entity now has a fitting icon instead of Home Assistant's default eye. The CI state, the last workflow result and the "workflow running" sensor change their icon with their state, and custom query sensors use a code icon.
- Repositories are now requested in batches of 10 instead of 50, so the first refresh of a long repository list no longer risks running into Home Assistant's startup limits.
- When GitHub fails for one batch of repositories (for example with a 502), the other batches are still updated and the affected repositories keep their last values, instead of every repository sensor turning unavailable.

## [1.5.0] - 2026-11-27

### Added

- **Reconfigure** can now replace the access token. The new token is checked against the enabled modules and must belong to the same GitHub account; leave the field empty to keep the current one.

## [1.4.0] - 2026-11-23

### Added

- Optional repository **traffic** sensors: unique visitors, page views, unique cloners and clones over the last 14 days, the peak visitor day, the top referrer and top page (top 5 as attributes), the visitor trend (last 7 complete days against the earlier days) and cloners per visitor. They are disabled by default and fetch nothing until you enable one. GitHub shows traffic only for repositories you have write access to; for other repositories the sensors are unavailable.

## [1.3.0] - 2026-11-15

### Added

- Optional **Followers** and **Following** sensors for your account. They are disabled by default and fetch nothing until you enable one.

## [1.2.4] - 2026-11-06

### Fixed

- The contribution time zone is resolved once during setup through Home Assistant instead of being read from disk on the event loop. The options form validates it the same way.
- Diagnostics no longer contain the GitHub account name: the entry title, unique ID, owner, repository names, and the name, query, variables and templates of custom queries are redacted.

## [1.2.3] - 2026-11-02

### Changed

- The README describes the installation through the HACS search instead of a custom repository. Adding the repository by hand stays documented as a fallback.

## [1.2.2] - 2026-10-27

### Fixed

- The most active hour and night owl score sensors no longer alternate between two values. Paginated GitHub responses that were answered with `304 Not Modified` lost their link to the next page, so every other refresh analysed only the newest 100 events instead of 300.

## [1.2.1] - 2026-10-27

### Changed

- New custom query sensors get an entity ID with the same prefix as the account's other entities, for example `sensor.github_octocat_followers` instead of `sensor.followers`. Existing query entities keep their entity ID; rename them in the entity settings to match.

## [1.2.0] - 2026-10-26

### Added

- Per repository: commits and active days on the default branch this month, and the change versus last month and last year (like for like, so a partial month is never compared with a full one).
- Per repository: pull requests and issues created this month.
- These counts include every author, unlike the account sensors, and come from the existing batched query, so tracking a repository still costs no extra request.

## [1.1.0] - 2026-10-26

### Added

- Adding repositories now offers a list of the most recently pushed repositories the token can read, with multi-select so several can be added at once. Typing a name still works, also when the list cannot be loaded.

### Changed

- New integration icon: a blue badge with a lion that has gear eyes.

### Fixed

- Adding a custom query no longer makes the account's other entities disappear. The query sensor used the account device, which Home Assistant then moved into the query's subentry. Query sensors now have no device, and an affected account device is moved back on startup. New query entities are named without the "GitHub <login>" prefix; existing entity IDs are unchanged.

## [1.0.2] - 2026-10-26

### Changed

- The longest-streak sensor is now named "Longest streak (last year)", because it covers the one-year window GitHub allows per request. Existing entity IDs are unchanged.

## [1.0.1] - 2026-10-26

### Changed

- The setup form now states that a single token serves all modules and recommends a classic token with `repo` and `read:org`.
- A classic token without the `repo` scope now gets a notice during setup that private data stays invisible, instead of passing silently.

## [1.0.0] - 2026-10-25

### Added

- Workflow run tracking per repository: last result, runs today, queued runs, failure rate over 7 and 30 days, average duration and a running indicator.
- Event entities and event-bus events for failed and recovered workflows, published releases, review requests and merged pull requests, with deduplication across restarts.
- Automation blueprints for failed workflow runs and review requests.
- Custom queries: add your own read-only GraphQL query as a sensor. Queries are validated (single `query`, cost cap, minimum interval), test-run before saving, and rendered with templates over `value_json`.
- Optional rhythm sensors: most active hour and night-owl score, labelled approximate.
- Optional work-in-progress sensors: average time to merge and stale pull requests.
- Year in review: service `github_pulse.year_in_review` and an optional text sensor.
- German translation.
- `CONTRIBUTING.md` and a documentation pass.
- Preset queries as starting points for custom queries.
- Service `github_pulse.query` to run a read-only GraphQL query and get the result as a response.

## [0.1.0] - 2026-10-25

First release.

### Added

- Config flow with token type detection, per-module permission checks, reauthentication, reconfiguration, options and diagnostics.
- Profile module: contributions, commits and pull requests this month, change versus the same span of last month and last year, busiest month, streaks, strongest weekday, optional review and issue counts.
- Monthly history store with a configurable multi-year backfill (default three years).
- Estimated language statistics (top language, shift versus last year) with commit-weighted and repository-count weighting.
- Repositories module: repositories as config subentries, one batched GraphQL request for all of them, one device each with stars, forks, issues, pull requests, latest release, CI state and optional extras.
- Search-based sensors for pull requests awaiting your review and your own open pull requests.
- Opt-in import of the monthly history into long-term statistics.
- Service `github_pulse.get_history` with a response.
