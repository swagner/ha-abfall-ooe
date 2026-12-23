"""Tests for the local date cache, the staleness issue and the switch time."""

from datetime import datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.abfall_ooe.api import AbfallOoeConnectionError, CalendarData
from custom_components.abfall_ooe.const import DOMAIN, RETRY_INTERVAL, UPDATE_INTERVAL

from .conftest import PICKUPS, TYPE_INTERVALS

NEXT = "sensor.aisthofen_1_perg_next_pickup"
REST = "sensor.aisthofen_1_perg_restabfall"


def local(*args) -> datetime:
    return datetime(*args, tzinfo=dt_util.get_default_time_zone())


@pytest.fixture
async def entry(hass: HomeAssistant, mock_client, freezer):
    await hass.config.async_set_time_zone("Europe/Vienna")
    freezer.move_to(local(2026, 10, 15, 8, 0))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Aisthofen 1, Perg",
        data={
            "district": "10", "city": "93290", "street": "5662262",
            "house_number": "97941052", "interval": "o4w", "interval_name": "4-wöchentlich",
            "intervals": TYPE_INTERVALS["t430"],
        },
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass: HomeAssistant, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def move_to(hass: HomeAssistant, freezer, when: datetime) -> None:
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "failure", [{"side_effect": AbfallOoeConnectionError("boom")}, {"return_value": CalendarData([], {})}]
)
async def test_keeps_dates_when_website_fails(
    hass: HomeAssistant, mock_client, entry, freezer, failure
) -> None:
    await setup(hass, entry)
    fetched = hass.states.get(NEXT).attributes["last_fetched"]
    coordinator = entry.runtime_data

    mock_client.get_calendar.configure_mock(**failure)
    freezer.tick(UPDATE_INTERVAL)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(REST).state == "2026-11-02"
    assert hass.states.get(NEXT).attributes["last_fetched"] == fetched
    assert coordinator.update_interval == RETRY_INTERVAL

    mock_client.get_calendar.configure_mock(
        side_effect=None, return_value=CalendarData(PICKUPS, TYPE_INTERVALS)
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(NEXT).attributes["last_fetched"] > fetched
    assert coordinator.update_interval == UPDATE_INTERVAL


async def test_cache_survives_restart(hass: HomeAssistant, mock_client, entry, hass_storage) -> None:
    await setup(hass, entry)
    assert f"{DOMAIN}.{entry.entry_id}" in hass_storage
    assert await hass.config_entries.async_unload(entry.entry_id)

    mock_client.get_calendar.side_effect = AbfallOoeConnectionError("boom")
    # The cache is unfiltered, so another interval can be chosen meanwhile.
    hass.config_entries.async_update_entry(entry, options={"interval": "o2w"})
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(REST).state == "2026-10-19"

    await hass.config_entries.async_remove(entry.entry_id)
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage


async def test_no_cache_or_only_past_dates_fails(
    hass: HomeAssistant, mock_client, entry, freezer
) -> None:
    mock_client.get_calendar.side_effect = AbfallOoeConnectionError("boom")
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    mock_client.get_calendar.side_effect = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    mock_client.get_calendar.side_effect = AbfallOoeConnectionError("boom")
    freezer.move_to(local(2026, 11, 17, 8, 0))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(NEXT).state == "unavailable"


async def test_unreadable_cache_is_ignored(
    hass: HomeAssistant, mock_client, entry, hass_storage
) -> None:
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": {"calendar": {}}}
    await setup(hass, entry)
    assert hass.states.get(REST).state == "2026-11-02"


async def test_stale_issue(hass: HomeAssistant, mock_client, entry, freezer) -> None:
    await setup(hass, entry)
    issues = ir.async_get(hass)
    issue_id = f"stale_data_{entry.entry_id}"
    mock_client.get_calendar.side_effect = AbfallOoeConnectionError("boom")

    freezer.tick(timedelta(days=2))
    await entry.runtime_data.async_refresh()
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    freezer.tick(timedelta(days=2))
    await entry.runtime_data.async_refresh()
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue.translation_placeholders == {
        "address": "Aisthofen 1, Perg",
        "last_success": "15.10.2026 08:00",
    }

    mock_client.get_calendar.side_effect = None
    await entry.runtime_data.async_refresh()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("switch_time", "after"),
    [(None, "2026-11-02"), ("00:00:00", "2026-11-02"), ("12:00:00", "2026-11-16")],
)
async def test_switch_time(
    hass: HomeAssistant, mock_client, entry, freezer, switch_time, after
) -> None:
    if switch_time:
        hass.config_entries.async_update_entry(entry, options={"switch_time": switch_time})
    await setup(hass, entry)
    # Only the clock triggers updates here, not a refresh.
    entry.runtime_data.update_interval = None

    await move_to(hass, freezer, local(2026, 11, 2, 0, 0, 2))
    assert hass.states.get(NEXT).state == "2026-11-02"
    assert hass.states.get(NEXT).attributes["days_until"] == 0

    await move_to(hass, freezer, local(2026, 11, 2, 12, 0, 1))
    assert hass.states.get(NEXT).state == after
    assert hass.states.get(NEXT).attributes["days_until"] == (14 if after == "2026-11-16" else 0)
    # Today's event stays in the calendar either way.
    assert hass.states.get("calendar.aisthofen_1_perg").state == "on"
