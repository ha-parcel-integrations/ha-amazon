"""Tests for following Amazon's driver on the live map."""

from datetime import timedelta
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.amazon_orders.account.errors import (
    AmazonApiError,
    AmazonAuthError,
    AmazonLiveRefusedError,
)
from custom_components.amazon_orders.account.live import LiveTracker
from custom_components.amazon_orders.account.pages import parse_live_location
from custom_components.amazon_orders.account.parcels import normalize_parcel
from custom_components.amazon_orders.const import DOMAIN

from ..fakes import fake_client
from ..payloads import (
    ACTIVE_CODE,
    DELIVERED_CODE,
    active_record,
    in_transit_record,
    live_answer,
)

OTHER_CODE = "AMZNL000000000003"


def _amazon(code: str = ACTIVE_CODE, **changes) -> dict:
    """An out-for-delivery parcel that Amazon's own fleet brings."""
    return normalize_parcel(
        {**active_record(code), "carrier_code": "Amazon", **changes}
    )


def _reading(**answer):
    return parse_live_location(live_answer(**answer))


async def _tracker(hass, *readings):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_live_location = AsyncMock(
        side_effect=list(readings) if len(readings) > 1 else None,
        return_value=readings[0] if len(readings) == 1 else None,
    )
    refresh = AsyncMock()
    tracker = LiveTracker(hass, entry, client, refresh)
    return tracker, client, refresh


async def test_nothing_out_for_delivery_asks_nothing(hass):
    tracker, client, _ = await _tracker(hass, _reading())

    tracker.async_set_parcels([normalize_parcel(in_transit_record())])
    await hass.async_block_till_done()

    client.async_live_location.assert_not_called()
    assert tracker.barcodes == []


async def test_a_parcel_amazon_delivers_is_followed_at_once(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    seen = []
    tracker.async_add_listener(lambda: seen.append(tracker.barcodes))

    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    client.async_live_location.assert_awaited_once_with(ACTIVE_CODE)
    assert tracker.reading(ACTIVE_CODE).stops_remaining == 5
    assert tracker.located == 1
    assert seen[-1] == [ACTIVE_CODE]
    tracker.async_stop()


async def test_the_position_is_asked_again_every_minute(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert client.async_live_location.await_count == 2
    tracker.async_stop()


async def test_a_third_party_carrier_or_a_stand_in_is_not_followed(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    stand_in = _amazon(barcode_source="shipment_key", tracking_id=None)

    tracker.async_set_parcels([normalize_parcel(active_record()), stand_in])
    await hass.async_block_till_done()

    client.async_live_location.assert_not_called()


async def test_nothing_left_out_for_delivery_stops_the_clock(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    tracker.async_set_parcels([])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert client.async_live_location.await_count == 1
    assert tracker.reading(ACTIVE_CODE) is None


async def test_delivered_on_the_map_refreshes_the_account_once(hass):
    tracker, client, refresh = await _tracker(
        hass, _reading(state="DELIVERED", stops=None, position=False)
    )
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    refresh.assert_awaited_once()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    # Not asked again until the poll has caught up with the delivery.
    assert client.async_live_location.await_count == 1
    assert tracker.reading(ACTIVE_CODE).position is None
    assert tracker.located == 0
    tracker.async_stop()


async def test_each_parcel_has_its_own_reading(hass):
    tracker, _, _ = await _tracker(
        hass, _reading(stops="7"), _reading(state="YOU_ARE_NEXT", stops=None)
    )

    tracker.async_set_parcels([_amazon(DELIVERED_CODE), _amazon(OTHER_CODE)])
    await hass.async_block_till_done()

    assert tracker.barcodes == [DELIVERED_CODE, OTHER_CODE]
    assert tracker.reading(DELIVERED_CODE).stops_remaining == 7
    assert tracker.reading(OTHER_CODE).state == "YOU_ARE_NEXT"
    tracker.async_stop()


async def test_an_unseen_state_warns_once(hass, caplog):
    tracker, _, _ = await _tracker(hass, _reading(state="SKIPPED_STOP"))
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert caplog.text.count("SKIPPED_STOP") == 1
    tracker.async_stop()


@pytest.mark.parametrize(
    "error",
    [
        AmazonApiError("HTTP 429", status_code=429),
        AmazonAuthError("redirected to sign-in"),
        AmazonLiveRefusedError("live map refused a fresh token"),
    ],
)
async def test_throttling_or_a_refusal_pauses_until_the_next_poll(hass, error):
    tracker, client, _ = await _tracker(hass, _reading())
    client.async_live_location.side_effect = error
    tracker.async_set_parcels([_amazon(), _amazon(OTHER_CODE)])
    await hass.async_block_till_done()
    # The second parcel waits too.
    assert client.async_live_location.await_count == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert client.async_live_location.await_count == 1

    client.async_live_location.side_effect = None
    tracker.async_set_parcels([_amazon()])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert tracker.reading(ACTIVE_CODE) is not None
    tracker.async_stop()


async def test_the_pause_ends_on_its_own_too(hass, freezer):
    tracker, client, _ = await _tracker(hass, _reading())
    client.async_live_location.side_effect = AmazonApiError("HTTP 503", status_code=503)
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    client.async_live_location.side_effect = None
    freezer.tick(timedelta(minutes=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert tracker.reading(ACTIVE_CODE) is not None
    tracker.async_stop()


@pytest.mark.parametrize(
    "error",
    [
        AmazonApiError("HTTP 500", status_code=500),
        aiohttp.ClientError(),
        TimeoutError(),
    ],
)
async def test_a_failed_request_keeps_the_position_and_carries_on(hass, error):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    client.async_live_location.side_effect = error
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert tracker.located == 1

    client.async_live_location.side_effect = None
    client.async_live_location.return_value = _reading(stops="4")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert tracker.reading(ACTIVE_CODE).stops_remaining == 4
    tracker.async_stop()


async def test_a_pause_drops_the_position(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    client.async_live_location.side_effect = AmazonApiError("HTTP 429", status_code=429)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert tracker.reading(ACTIVE_CODE) is None
    tracker.async_stop()


async def test_an_empty_answer_drops_the_position(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker.async_set_parcels([_amazon()])
    await hass.async_block_till_done()

    client.async_live_location.return_value = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert tracker.reading(ACTIVE_CODE) is None
    tracker.async_stop()


async def test_a_tick_while_one_runs_is_skipped(hass):
    tracker, client, _ = await _tracker(hass, _reading())
    tracker._targets = {ACTIVE_CODE: ACTIVE_CODE}
    tracker._busy = True

    await tracker._async_tick()

    client.async_live_location.assert_not_called()


async def test_a_removed_listener_is_not_called(hass):
    tracker, _, _ = await _tracker(hass, _reading())
    seen = []
    remove = tracker.async_add_listener(lambda: seen.append(1))
    remove()

    tracker.async_set_parcels([])

    assert seen == []
