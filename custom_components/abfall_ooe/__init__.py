"""The Abfall OÖ integration: waste pickup dates from ooe-umweltverbaende.at."""

from __future__ import annotations

import aiohttp
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_change

from .api import AbfallOoeClient
from .const import DOMAIN, ISSUE_STALE
from .coordinator import AbfallOoeConfigEntry, AbfallOoeCoordinator, cache_store

PLATFORMS: list[Platform] = [Platform.CALENDAR, Platform.SENSOR]


def create_client(hass: HomeAssistant) -> AbfallOoeClient:
    """Client with its own cookie jar; the site keeps the address in the session."""
    return AbfallOoeClient(
        async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar())
    )


async def async_setup_entry(hass: HomeAssistant, entry: AbfallOoeConfigEntry) -> bool:
    """Set up Abfall OÖ from a config entry."""
    coordinator = AbfallOoeCoordinator(hass, entry, create_client(hass))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    @callback
    def _day_changed(_now) -> None:
        # "Next pickup" depends on the current time, not only on fetched data.
        coordinator.async_update_listeners()

    entry.async_on_unload(
        async_track_time_change(hass, _day_changed, hour=0, minute=0, second=1)
    )
    switch = coordinator.switch_time
    entry.async_on_unload(
        async_track_time_change(
            hass, _day_changed, hour=switch.hour, minute=switch.minute, second=switch.second
        )
    )
    entry.async_on_unload(coordinator.async_delete_issue)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AbfallOoeConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AbfallOoeConfigEntry) -> None:
    """Delete the cached dates and a pending issue together with the entry."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_STALE}_{entry.entry_id}")
    await cache_store(hass, entry.entry_id).async_remove()
