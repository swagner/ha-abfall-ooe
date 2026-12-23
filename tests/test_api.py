"""Tests for the HTTP client against a mocked website."""

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.abfall_ooe import create_client
from custom_components.abfall_ooe.api import (
    BASE_URL,
    CALENDAR_PAGE,
    AbfallOoeConnectionError,
    AbfallOoeLocationError,
    Location,
)
from custom_components.abfall_ooe.parser import parse_ajax_urls, parse_location_form

PAGE = (Path(__file__).parent / "fixtures" / "calendar.html").read_text(encoding="utf-8")
FORM_URL = BASE_URL + parse_location_form(PAGE).action
LOCATION = Location("10", "1", "2", "3")


async def test_lookup_posts_parent_id(hass: HomeAssistant, aioclient_mock) -> None:
    city_url = parse_ajax_urls(PAGE)["ajaxCityUrl"]
    aioclient_mock.get(CALENDAR_PAGE, text=PAGE)
    aioclient_mock.post(city_url, text='[{"uid": 109110, "title": "Perg"}, {"uid": 1, "title": ""}]')

    assert await create_client(hass).get_cities("10") == {"109110": "Perg"}
    method, _, data, _ = aioclient_mock.mock_calls[-1]
    assert method.lower() == "post"
    assert data == {"tx_ecxumweltprofis_pi2[district]": "10"}


async def test_get_calendar(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(CALENDAR_PAGE, text=PAGE)
    aioclient_mock.post(FORM_URL, text="")
    calendar = await create_client(hass).get_calendar(LOCATION)
    assert len(calendar.pickups) == 7
    assert "t430" in calendar.type_intervals


async def test_form_is_posted_to_the_domain_the_page_came_from(
    hass: HomeAssistant, aioclient_mock
) -> None:
    client = create_client(hass)
    client._page = PAGE
    new_page = CALENDAR_PAGE.replace(BASE_URL, "https://moved.example")
    requests = []

    async def _request_with_url(method, url, **kwargs):
        requests.append((method, url))
        return ("" if method == "POST" else PAGE), new_page

    client._request_with_url = _request_with_url
    await client.get_calendar(LOCATION)
    assert requests[1][0] == "POST"
    assert requests[1][1].startswith("https://moved.example/")
    assert requests[2] == ("GET", new_page)


@pytest.mark.parametrize(
    ("status", "error"), [(400, AbfallOoeLocationError), (500, AbfallOoeConnectionError)]
)
async def test_rejected_location(hass: HomeAssistant, aioclient_mock, status, error) -> None:
    aioclient_mock.get(CALENDAR_PAGE, text=PAGE)
    aioclient_mock.post(FORM_URL, status=status, text="Bitte wählen Sie den Bezirk erneut aus.")
    with pytest.raises(error):
        await create_client(hass).get_calendar(LOCATION)
