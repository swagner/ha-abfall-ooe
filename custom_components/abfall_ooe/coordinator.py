"""Data update coordinator for Abfall OÖ."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AbfallOoeClient,
    AbfallOoeError,
    AbfallOoeLocationError,
    AbfallOoeParseError,
    CalendarData,
    Location,
)
from .const import (
    CONF_CITY,
    CONF_DISTRICT,
    CONF_HOUSE_NUMBER,
    CONF_INTERVAL,
    CONF_STREET,
    CONF_SWITCH_TIME,
    DEFAULT_SWITCH_TIME,
    DOMAIN,
    ISSUE_STALE,
    LOGGER,
    NAME_SUFFIX,
    RETRY_INTERVAL,
    STALE_AFTER,
    STORAGE_VERSION,
    UPDATE_INTERVAL,
)
from .parser import Pickup, filter_pickups

type AbfallOoeConfigEntry = ConfigEntry[AbfallOoeCoordinator]


def cache_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The last successfully fetched calendar of one address."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")


def _find_by_name(choices: dict[str, str], name: str | None) -> str | None:
    if not name:
        return None
    if len(choices) == 1 and "Alle" in choices.values():
        # Municipalities with one schedule offer just "Alle" instead of a list.
        return next(iter(choices))
    matches = [uid for uid, title in choices.items() if title.casefold() == name.casefold()]
    return matches[0] if len(matches) == 1 else None


class AbfallOoeCoordinator(DataUpdateCoordinator[list[Pickup]]):
    """Fetches the pickup calendar for one address."""

    config_entry: AbfallOoeConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: AbfallOoeConfigEntry, client: AbfallOoeClient
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.last_success: datetime | None = None
        self._store = cache_store(hass, entry.entry_id)
        # Unfiltered, so a changed interval also works on cached data.
        self._calendar: CalendarData | None = None
        self._using_cache = False

    @property
    def location(self) -> Location:
        data = self.config_entry.data
        return Location(
            district=data[CONF_DISTRICT],
            city=data[CONF_CITY],
            street=data[CONF_STREET],
            house_number=data[CONF_HOUSE_NUMBER],
        )

    def _setting(self, key: str) -> str | None:
        """Options (from the options flow) take precedence over setup data."""
        if key in self.config_entry.options:
            return self.config_entry.options[key]
        return self.config_entry.data.get(key)

    @property
    def interval(self) -> str | None:
        return self._setting(CONF_INTERVAL)

    @property
    def interval_name(self) -> str | None:
        return self._setting(CONF_INTERVAL + NAME_SUFFIX)

    @property
    def switch_time(self) -> time:
        return time.fromisoformat(self._setting(CONF_SWITCH_TIME) or DEFAULT_SWITCH_TIME)

    def first_day(self) -> date:
        """First day that still counts as upcoming, given the switch time."""
        now = dt_util.now()
        if self.switch_time != time.min and now.time() >= self.switch_time:
            return now.date() + timedelta(days=1)
        return now.date()

    async def _async_setup(self) -> None:
        """Load the dates of the last successful fetch."""
        stored = await self._store.async_load()
        if stored is None:
            return
        try:
            calendar = CalendarData.from_dict(stored["calendar"])
            last_success = datetime.fromisoformat(stored["last_success"])
        except (KeyError, TypeError, ValueError):
            LOGGER.warning("Ignoring unreadable cache of %s", self.config_entry.title)
            return
        self._calendar = calendar
        self.last_success = last_success

    async def _async_update_data(self) -> list[Pickup]:
        """Fetch the calendar; fall back to the cached one if that fails."""
        has_cache = self._calendar is not None and any(
            p.date >= dt_util.now().date() for p in self._calendar.pickups
        )
        try:
            calendar = await self._async_fetch()
            if not calendar.pickups and has_cache:
                raise AbfallOoeParseError("The website returned no pickup dates")
        except AbfallOoeError as err:
            self._async_check_stale()
            self.update_interval = RETRY_INTERVAL
            if not has_cache:
                raise UpdateFailed(str(err)) from err
            if not self._using_cache:
                LOGGER.warning(
                    "Fetching pickup dates for %s failed, using the saved ones: %s",
                    self.config_entry.title,
                    err,
                )
            self._using_cache = True
        else:
            self._calendar = calendar
            self._using_cache = False
            self.last_success = dt_util.utcnow()
            self.update_interval = UPDATE_INTERVAL
            self.async_delete_issue()
            await self._store.async_save(
                {
                    "last_success": self.last_success.isoformat(),
                    "calendar": calendar.as_dict(),
                }
            )
        return filter_pickups(
            self._calendar.pickups,
            self._calendar.type_intervals,
            self.interval,
            self.interval_name,
        )

    async def _async_fetch(self) -> CalendarData:
        try:
            calendar = await self.client.get_calendar(self.location)
        except AbfallOoeLocationError:
            if not await self._async_relocate():
                raise
            return await self.client.get_calendar(self.location)
        if not calendar.pickups and await self._async_relocate():
            calendar = await self.client.get_calendar(self.location)
        return calendar

    @property
    def _issue_id(self) -> str:
        return f"{ISSUE_STALE}_{self.config_entry.entry_id}"

    def _async_check_stale(self) -> None:
        """Tell the user if the dates have not been refreshed for days."""
        if self.last_success is None or dt_util.utcnow() - self.last_success < STALE_AFTER:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_STALE,
            translation_placeholders={
                "address": self.config_entry.title,
                "last_success": dt_util.as_local(self.last_success).strftime("%d.%m.%Y %H:%M"),
            },
        )

    def async_delete_issue(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    async def _async_relocate(self) -> bool:
        """Look the address up again by name if its IDs stopped working.

        The site's city/street/house-number IDs are database keys that may be
        regenerated when new data is imported; the names are stable.
        """
        data = self.config_entry.data
        city = _find_by_name(
            await self.client.get_cities(data[CONF_DISTRICT]), data.get(CONF_CITY + NAME_SUFFIX)
        )
        if city is None:
            return False
        street = _find_by_name(
            await self.client.get_streets(city), data.get(CONF_STREET + NAME_SUFFIX)
        )
        if street is None:
            return False
        house_number = _find_by_name(
            await self.client.get_house_numbers(street),
            data.get(CONF_HOUSE_NUMBER + NAME_SUFFIX),
        )
        if house_number is None:
            return False

        new_ids = {CONF_CITY: city, CONF_STREET: street, CONF_HOUSE_NUMBER: house_number}
        if all(data[key] == value for key, value in new_ids.items()):
            return False
        LOGGER.info("Address IDs of %s changed on the website, updating", self.config_entry.title)
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**data, **new_ids}, unique_id=house_number
        )
        return True

    def waste_types(self) -> dict[str, str]:
        """{waste_type_id: name} of all types in the current data."""
        return {p.waste_type_id: p.waste_type for p in self.data or []}

    def upcoming(self, first_day: date, waste_type_id: str | None = None) -> list[Pickup]:
        """Pickups from the given day on, optionally for a single waste type."""
        return [
            p
            for p in self.data or []
            if p.date >= first_day
            and (waste_type_id is None or p.waste_type_id == waste_type_id)
        ]
