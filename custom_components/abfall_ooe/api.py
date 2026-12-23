"""Async client for the ooe-umweltverbaende.at pickup calendar.

The site is a TYPO3/Extbase app without a public API. The flow is:

1. GET the calendar page -> session cookie, hidden form tokens and the
   ``ajax*Url`` lookup endpoints (signed with a cHash).
2. Lookups take the parent ID as POST field and return JSON lists of
   ``{"uid": ..., "title": ...}``.
3. POST the chosen location to the form action; the location is stored in
   the session (``fe_typo_user`` cookie). Unknown IDs are answered with
   HTTP 400.
4. GET the calendar page again -> the pickup table is rendered server side.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any
from urllib.parse import urljoin

import aiohttp

from .parser import (
    Pickup,
    parse_ajax_urls,
    parse_districts,
    parse_location_form,
    parse_pickups,
    parse_redirect,
    parse_type_intervals,
)

BASE_URL = "https://www.ooe-umweltverbaende.at"
CALENDAR_PAGE = f"{BASE_URL}/linz-land/module/wann-wird-mein-abfall-abgeholt.html"
FORM_PREFIX = "tx_ecxumweltprofis_pi2"
TIMEOUT = aiohttp.ClientTimeout(total=30)
HEADERS = {"User-Agent": "HomeAssistant-abfall_ooe"}


class AbfallOoeError(Exception):
    """Base error."""


class AbfallOoeConnectionError(AbfallOoeError):
    """The site could not be reached or answered with an error."""


class AbfallOoeLocationError(AbfallOoeError):
    """The site rejected the address, i.e. its IDs are no longer valid."""


class AbfallOoeParseError(AbfallOoeError):
    """The site's markup changed and could not be parsed."""


@dataclass(frozen=True)
class Location:
    """IDs of a fully selected address."""

    district: str
    city: str
    street: str
    house_number: str


@dataclass(frozen=True)
class CalendarData:
    """Result of a calendar fetch."""

    pickups: list[Pickup]
    type_intervals: dict[str, dict[str, str]]

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable form for the local cache."""
        return {
            "pickups": [{**asdict(p), "date": p.date.isoformat()} for p in self.pickups],
            "type_intervals": self.type_intervals,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CalendarData:
        return cls(
            pickups=[
                Pickup(**{**p, "date": date.fromisoformat(p["date"])}) for p in data["pickups"]
            ],
            type_intervals=data["type_intervals"],
        )


class AbfallOoeClient:
    """Talks to ooe-umweltverbaende.at.

    The session must have its own cookie jar: the selected location lives in
    the server-side session, so it must not be shared with other users of the
    session.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._page: str | None = None
        self._page_url = CALENDAR_PAGE

    async def _request(self, method: str, url: str, **kwargs) -> str:
        return (await self._request_with_url(method, url, **kwargs))[0]

    async def _request_with_url(self, method: str, url: str, **kwargs) -> tuple[str, str]:
        """Return the body and the final URL after redirects."""
        try:
            async with self._session.request(
                method, url, headers=HEADERS, timeout=TIMEOUT, **kwargs
            ) as resp:
                resp.raise_for_status()
                return await resp.text(), str(resp.url)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise AbfallOoeConnectionError(f"{method} {url} failed: {err}") from err

    async def _load_page(self, force: bool = False) -> str:
        if self._page is None or force:
            # Remember where we ended up: if the site moves to another domain, a
            # form POST to the old one would lose its body in the redirect.
            self._page, self._page_url = await self._request_with_url("GET", CALENDAR_PAGE)
        return self._page

    async def _lookup(self, name: str, field: str, value: str) -> dict[str, str]:
        urls = parse_ajax_urls(await self._load_page())
        if name not in urls:
            raise AbfallOoeParseError(f"Lookup endpoint {name} not found on page")
        body = await self._request("POST", urls[name], data={f"{FORM_PREFIX}[{field}]": value})
        try:
            return {
                str(item["uid"]): str(item["title"]).strip()
                for item in json.loads(body)
                if str(item.get("title", "")).strip()
            }
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise AbfallOoeParseError(f"{name} returned unexpected data") from err

    async def get_districts(self) -> dict[str, str]:
        districts = parse_districts(await self._load_page())
        if not districts:
            raise AbfallOoeParseError("District list not found on page")
        return districts

    async def get_cities(self, district: str) -> dict[str, str]:
        return await self._lookup("ajaxCityUrl", "district", district)

    async def get_streets(self, city: str) -> dict[str, str]:
        return await self._lookup("ajaxStreetUrl", "city", city)

    async def get_house_numbers(self, street: str) -> dict[str, str]:
        return await self._lookup("ajaxHouseNumberUrl", "street", street)

    async def get_calendar(self, location: Location) -> CalendarData:
        """Select the location in the session and return its pickups."""
        page = await self._load_page(force=True)
        form = parse_location_form(page)
        if form is None:
            raise AbfallOoeParseError("Location form not found on page")

        data = dict(form.hidden_fields)
        data.update(
            {
                f"{FORM_PREFIX}[location][district]": location.district,
                f"{FORM_PREFIX}[location][city]": location.city,
                f"{FORM_PREFIX}[location][street]": location.street,
                f"{FORM_PREFIX}[location][houseNumber]": location.house_number,
            }
        )
        try:
            body = await self._request("POST", urljoin(self._page_url, form.action), data=data)
        except AbfallOoeConnectionError as err:
            cause = err.__cause__
            if isinstance(cause, aiohttp.ClientResponseError) and cause.status == 400:
                raise AbfallOoeLocationError("The site rejected the address IDs") from err
            raise

        calendar_url = parse_redirect(body) or self._page_url
        page = await self._request("GET", calendar_url)
        return CalendarData(
            pickups=parse_pickups(page),
            type_intervals=parse_type_intervals(page),
        )
