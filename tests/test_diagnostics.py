"""Tests for diagnostics."""

from __future__ import annotations

import json
from collections.abc import Callable

from custom_components.github_pulse.const import (
    CONF_MODULES,
    CONF_OWNER,
    CONF_QUERY_NAME,
    CONF_TOKEN_TYPE,
    DOMAIN,
    SUBENTRY_QUERY,
)
from custom_components.github_pulse.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests.fake_http import FakeSession
from tests.test_query_sensor import RESULT as QUERY_RESULT
from tests.test_query_sensor import _data as query_data


async def test_diagnostics_redact_token_and_account(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(FakeSession())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="octocat",
        title="octocat",
        data={
            CONF_ACCESS_TOKEN: "ghp_super_secret",
            CONF_OWNER: "octocat",
            CONF_TOKEN_TYPE: "classic",
            CONF_MODULES: ["repositories", "profile"],
        },
        subentries_data=[
            ConfigSubentryData(
                subentry_type="unrelated",
                title="octocat/hello",
                unique_id="octocat/hello",
                data={
                    "repository": "octocat/hello",
                    "query": '{ user(login: "octocat") { id } }',
                    "variables": "login: octocat",
                    "name": "octocat issues",
                    "state_template": "{{ value }} for octocat",
                    "attributes_template": "{{ {'who': 'octocat'} }}",
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    entry.runtime_data.client.budget.update_from_headers(
        {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "4990",
            "X-RateLimit-Reset": "99999999999",
            "X-RateLimit-Resource": "graphql",
        }
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    dumped = json.dumps(diagnostics)
    assert "ghp_super_secret" not in dumped
    assert "octocat" not in dumped
    assert diagnostics["entry"]["data"][CONF_ACCESS_TOKEN] == "**REDACTED**"
    assert diagnostics["entry"]["data"][CONF_OWNER] == "**REDACTED**"
    assert diagnostics["entry"]["title"] == "**REDACTED**"
    assert diagnostics["entry"]["unique_id"] == "**REDACTED**"
    assert diagnostics["modules"] == ["profile", "repositories"]
    assert diagnostics["rate_budget"]["graphql"]["remaining"] == 4990


async def test_diagnostics_report_requests_and_group_timings(
    hass: HomeAssistant, patch_session: Callable[[FakeSession], None]
) -> None:
    patch_session(FakeSession(QUERY_RESULT))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="octocat",
        title="octocat",
        data={
            CONF_ACCESS_TOKEN: "token",
            CONF_OWNER: "octocat",
            CONF_TOKEN_TYPE: "classic",
            CONF_MODULES: ["repositories"],
        },
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_QUERY,
                title="octocat stars",
                unique_id="octocat stars",
                data=query_data(**{CONF_QUERY_NAME: "octocat stars"}),
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    subentry_id = next(iter(entry.subentries))

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["requests"]["total"] == 1
    assert diagnostics["requests"]["peak_in_flight"] == 1
    query = diagnostics["coordinators"][f"query_{subentry_id}"]
    assert query["groups"]["query"]["requests"] == 1
    assert query["groups"]["query"]["success"] is True
    assert query["groups"]["query"]["duration"] >= 0
    assert "octocat" not in json.dumps(
        {k: diagnostics[k] for k in ("requests", "coordinators")}
    )
