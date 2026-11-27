"""Tests for the driver trackers that show Amazon's live map in Home Assistant."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.const import STATE_NOT_HOME, STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.amazon_orders.account.pages import parse_live_location
from custom_components.amazon_orders.const import (
    CONF_COUNTRY,
    CONF_LIVE_TRACKING,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from custom_components.amazon_orders.device_tracker import driver_unique_id

from .fakes import fake_client
from .payloads import (
    ACTIVE_CODE,
    COUNTRY,
    DELIVERED_CODE,
    DRIVER_LAT,
    DRIVER_LON,
    HOME_LAT,
    active_record,
    in_transit_record,
    live_answer,
)

PARCELS = "custom_components.amazon_orders.AmazonClient"


def _amazon(code: str = ACTIVE_CODE) -> dict:
    return {**active_record(code), "carrier_code": "Amazon"}


def _client(reading=None, *records):
    client = fake_client()
    client.async_get_parcels.return_value = list(records) or [_amazon()]
    client.async_live_location = AsyncMock(return_value=reading)
    return client


async def _setup(hass, client, *, live: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=COUNTRY,
        data={CONF_COUNTRY: COUNTRY, CONF_REFRESH_TOKEN: "token"},
        options={CONF_LIVE_TRACKING: live},
    )
    entry.add_to_hass(hass)
    with patch(PARCELS, return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _driver_id(hass, entry, code: str = ACTIVE_CODE) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, driver_unique_id(entry.entry_id, code)
    )


async def _poll(hass, entry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_the_driver_shows_on_the_map(hass):
    entry = await _setup(hass, _client(parse_live_location(live_answer(stops="3"))))

    state = hass.states.get(_driver_id(hass, entry))

    assert state.state == STATE_NOT_HOME
    assert state.attributes["latitude"] == DRIVER_LAT
    assert state.attributes["longitude"] == DRIVER_LON
    assert state.attributes["gps_accuracy"] == 4.7
    assert state.attributes["barcode"] == ACTIVE_CODE
    assert state.attributes["stops_remaining"] == 3
    assert state.attributes["next_stop"] is False
    assert state.attributes["located_at"].startswith("2026-09-21T14:13:20")
    assert ACTIVE_CODE in state.attributes["friendly_name"]
    # The delivery address is never published.
    assert str(HOME_LAT) not in str(state.attributes)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_driver_moves_with_each_answer(hass):
    client = _client(None)
    entry = await _setup(hass, client)
    client.async_live_location.return_value = parse_live_location(
        live_answer(state="YOU_ARE_NEXT", stops=None)
    )

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    state = hass.states.get(_driver_id(hass, entry))
    assert state.attributes["next_stop"] is True
    assert state.attributes["stops_remaining"] is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_driver_is_unavailable_without_a_position(hass):
    entry = await _setup(hass, _client(None))

    assert hass.states.get(_driver_id(hass, entry)).state == STATE_UNAVAILABLE
    await hass.config_entries.async_unload(entry.entry_id)


async def test_each_parcel_gets_its_own_driver(hass):
    reading = parse_live_location(live_answer())
    entry = await _setup(hass, _client(reading, _amazon(), _amazon(DELIVERED_CODE)))

    assert _driver_id(hass, entry) is not None
    assert _driver_id(hass, entry, DELIVERED_CODE) is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_parcel_no_longer_out_for_delivery_loses_its_driver(hass):
    client = _client(parse_live_location(live_answer()))
    entry = await _setup(hass, client)

    client.async_get_parcels.return_value = [in_transit_record()]
    await _poll(hass, entry)

    assert _driver_id(hass, entry) is None


async def test_a_partly_read_list_keeps_the_driver(hass):
    client = _client(parse_live_location(live_answer()))
    entry = await _setup(hass, client)

    client.listing_complete = False
    client.async_get_parcels.return_value = []
    await _poll(hass, entry)

    assert _driver_id(hass, entry) is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_live_tracking_no_driver(hass):
    client = _client(parse_live_location(live_answer()))
    entry = await _setup(hass, client, live=False)

    assert _driver_id(hass, entry) is None
    client.async_live_location.assert_not_called()


async def test_turning_live_tracking_off_removes_the_drivers(hass):
    client = _client(parse_live_location(live_answer()))
    entry = await _setup(hass, client)
    assert _driver_id(hass, entry) is not None

    with patch(PARCELS, return_value=client):
        hass.config_entries.async_update_entry(
            entry, options={CONF_LIVE_TRACKING: False}
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert _driver_id(hass, entry) is None
