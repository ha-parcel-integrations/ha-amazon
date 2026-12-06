"""Tests for the Amazon coordinator: fetching and events.

The parcel mapping itself is covered by ``test_parcels.py``.
"""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_orders.account.coordinator import AmazonCoordinator
from custom_components.amazon_orders.account.errors import AmazonAuthError
from custom_components.amazon_orders.account.parcels import normalize_parcel
from custom_components.amazon_orders.const import (
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DOMAIN,
    ParcelStatus,
)

from ..fakes import fake_client
from ..payloads import (
    ACTIVE_CODE,
    COUNTRY,
    DELIVERED_SHIPMENT,
    FAKE_PHOTO_URL,
    ORDER_ID,
    active_record,
    delivered_record,
    in_transit_record,
    untracked_record,
)


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=COUNTRY,
        unique_id=COUNTRY,
        data={"country": COUNTRY, "refresh_token": "token", "device_serial": "SERIAL"},
        # Keep-most-recent-100 so the delivered-retention filter never trims
        # the (old, fixed-date) sample parcels these tests assert on.
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 100,
        },
    )


# ---------------------------------------------------------------------------
# fetching
# ---------------------------------------------------------------------------


async def test_update_splits_active_and_delivered(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = [active_record(), delivered_record()]
    coordinator = AmazonCoordinator(hass, client, entry)

    data = await coordinator._async_update_data()

    assert [parcel["barcode"] for parcel in data] == [ACTIVE_CODE]
    assert len(coordinator.delivered) == 1
    assert coordinator.last_success_time is not None


async def test_update_handles_an_empty_account(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = []
    coordinator = AmazonCoordinator(hass, client, entry)

    assert await coordinator._async_update_data() == []


async def test_expired_session_triggers_reauth(hass):
    """An expired session must start reauth, not retry forever."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.side_effect = AmazonAuthError("HTTP 401")
    coordinator = AmazonCoordinator(hass, client, entry)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------


async def test_first_refresh_fires_nothing(hass):
    """Otherwise every restart floods the user with "registered" events."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = [active_record()]
    coordinator = AmazonCoordinator(hass, client, entry)

    fired = []
    for suffix in (
        "parcel_registered",
        "parcel_status_changed",
        "parcel_delivered",
        "parcel_delivery_time_changed",
    ):
        hass.bus.async_listen(f"{DOMAIN}_{suffix}", lambda e: fired.append(e))

    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert fired == []


async def test_event_carries_device_id(hass):
    from homeassistant.helpers import device_registry as dr

    entry = _entry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
    )
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_status_changed", lambda e: events.append(e))

    client.async_get_parcels.return_value = [in_transit_record()]
    await coordinator._async_update_data()
    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events[0].data["device_id"] == device.id


async def test_fires_status_changed_event(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_status_changed", lambda e: events.append(e))

    client.async_get_parcels.return_value = [in_transit_record()]
    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["old_status"] == ParcelStatus.IN_TRANSIT
    assert events[0].data["new_status"] == ParcelStatus.OUT_FOR_DELIVERY


async def test_delivery_fires_delivered_event_and_not_status_changed(hass):
    """The hop to delivered fires exactly one, dedicated event."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)

    delivered = []
    changed = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: delivered.append(e))
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_status_changed", lambda e: changed.append(e)
    )

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    client.async_get_parcels.return_value = [delivered_record(ACTIVE_CODE)]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert changed == []
    assert len(delivered) == 1
    assert delivered[0].data["status"] == ParcelStatus.DELIVERED


async def test_no_events_for_parcel_first_seen_delivered(hass):
    """A parcel already delivered when it first appears fires nothing."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)

    fired = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: fired.append(e))
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: fired.append(e))

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()  # first refresh seeds the state
    client.async_get_parcels.return_value = [active_record(), delivered_record()]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert fired == []


async def test_fires_registered_event_for_new_parcel(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)

    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: events.append(e))

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()  # first refresh: suppressed
    client.async_get_parcels.return_value = [
        active_record(),
        active_record("AMZNL000000000888"),
    ]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["barcode"] == "AMZNL000000000888"


async def test_parcels_reached_late_after_a_restart_are_not_new(hass):
    """The capped fan-out needs a few polls to list everything again."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: events.append(e))

    client.listing_complete = False
    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    client.async_get_parcels.return_value = [
        active_record(),
        active_record("AMZNL000000000777"),
    ]
    await coordinator._async_update_data()
    client.listing_complete = True
    client.async_get_parcels.return_value = [
        active_record(),
        active_record("AMZNL000000000777"),
        active_record("AMZNL000000000888"),
    ]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert [event.data["barcode"] for event in events] == ["AMZNL000000000888"]


async def test_a_stand_in_turning_into_its_tracking_id_is_not_new(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    registered = []
    changed = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: registered.append(e))
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_status_changed", lambda e: changed.append(e)
    )

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    stand_in = untracked_record()
    client.async_get_parcels.return_value = [active_record(), stand_in]
    await coordinator._async_update_data()
    tracked = {
        **stand_in,
        "barcode_source": "tracking_id",
        "tracking_id": "AMZNL000000000999",
        "milestone": "SHIPPED",
    }
    client.async_get_parcels.return_value = [active_record(), tracked]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert [event.data["barcode"] for event in registered] == ["SHIPnotrack1"]
    assert [event.data["barcode"] for event in changed] == ["AMZNL000000000999"]


async def test_a_line_that_gains_its_shipment_id_on_dispatch_is_not_new(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    registered = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: registered.append(e))

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()
    stand_in = {
        **untracked_record(),
        "shipment_id": f"{ORDER_ID}-lineitem0001",
        "line_item_ids": ["lineitem0001"],
    }
    client.async_get_parcels.return_value = [active_record(), stand_in]
    await coordinator._async_update_data()
    shipped = {
        **stand_in,
        "shipment_id": "SHIPdispatched1",
        "barcode_source": "tracking_id",
        "tracking_id": "AMZNL000000000998",
        "milestone": "SHIPPED",
    }
    client.async_get_parcels.return_value = [active_record(), shipped]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert [event.data["barcode"] for event in registered] == [
        f"{ORDER_ID}-lineitem0001"
    ]


async def test_a_parcel_the_delivered_list_leaves_out_still_fires_delivered(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=COUNTRY,
        unique_id=COUNTRY,
        data={"country": COUNTRY, "refresh_token": "token", "device_serial": "SERIAL"},
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 1,
        },
    )
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    events = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: events.append(e))

    older, newer = delivered_record("AMZNL000000000777"), delivered_record()
    older["delivered_on"] = "2026-10-01"
    older["shipment_id"] = "SHIPolder01"
    client.async_get_parcels.return_value = [
        active_record("AMZNL000000000777"),
        active_record(),
    ]
    await coordinator._async_update_data()
    client.async_get_parcels.return_value = [
        {**older, "tracking_id": "AMZNL000000000777"},
        {**newer, "tracking_id": ACTIVE_CODE},
    ]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert sorted(event.data["barcode"] for event in events) == sorted(
        ["AMZNL000000000777", ACTIVE_CODE]
    )
    assert len(coordinator.delivered) == 1


def _with_window(monkeypatch, window: dict[str, str | None]):
    """Amazon reports no window, so inject one to exercise the shared event path."""
    from custom_components.amazon_orders.account import coordinator as module

    original = module.normalize_parcel

    def patched(raw, *, include_history=False):
        parcel = original(raw, include_history=include_history)
        parcel["planned_from"] = window["from"]
        parcel["planned_to"] = window["to"]
        return parcel

    monkeypatch.setattr(module, "normalize_parcel", patched)


async def test_fires_delivery_time_changed_event(hass, monkeypatch):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    window = {"from": "2026-04-29T13:00:00Z", "to": "2026-04-29T15:00:00Z"}
    _with_window(monkeypatch, window)

    events = []
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_delivery_time_changed", lambda e: events.append(e)
    )

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()  # first refresh: suppressed

    window.update({"from": "2026-04-29T16:00:00Z", "to": "2026-04-29T18:00:00Z"})
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["new_planned_from"] == "2026-04-29T16:00:00Z"


async def test_losing_the_eta_is_silent(hass, monkeypatch):
    """value -> null just means the carrier lost the window; not worth an alert."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    window = {"from": "2026-04-29T13:00:00Z", "to": "2026-04-29T15:00:00Z"}
    _with_window(monkeypatch, window)

    events = []
    hass.bus.async_listen(
        f"{DOMAIN}_parcel_delivery_time_changed", lambda e: events.append(e)
    )

    client.async_get_parcels.return_value = [active_record()]
    await coordinator._async_update_data()

    window.update({"from": None, "to": None})
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert events == []


async def test_skipped_from_fetch_counts_the_final_shipments(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.final_count = 3
    coordinator = AmazonCoordinator(hass, client, entry)
    assert coordinator.skipped_from_fetch == 3


async def test_device_id_is_resolved_once(hass):
    from homeassistant.helpers import device_registry as dr

    entry = _entry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
    )
    coordinator = AmazonCoordinator(hass, fake_client(), entry)

    assert coordinator._device_id() == device.id
    dr.async_get(hass).async_remove_device(device.id)
    assert coordinator._device_id() == device.id  # cached


async def test_a_record_without_any_key_fires_no_events(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    fired = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_registered", lambda e: fired.append(e))

    client.async_get_parcels.return_value = []
    await coordinator._async_update_data()
    keyless = active_record()
    keyless["tracking_id"] = None
    keyless["shipment_id"] = None
    client.async_get_parcels.return_value = [keyless]
    data = await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert len(data) == 1 and data[0]["barcode"] is None
    assert fired == []


async def test_a_line_with_no_recognised_status_and_no_tracking_is_not_incoming(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    unreadable = active_record()
    unreadable.update(
        tracking_id=None,
        track_path=None,
        milestone=None,
        events=[],
        order_status="Gibberish",
        barcode_source="shipment_key",
    )
    client.async_get_parcels.return_value = [unreadable, active_record()]

    data = await coordinator._async_update_data()

    assert [p["barcode"] for p in data] == [ACTIVE_CODE]
    assert len(coordinator.unresolved) == 1
    assert coordinator.unresolved[0]["status"] == ParcelStatus.UNKNOWN
    assert coordinator.delivered == []


async def test_business_lines_are_stored_and_restored(hass, hass_storage):
    entry = _entry()
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.business_lines.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"lines": [["000-1", "Item", "SHIP1", "/progress-tracker/package?x"]]},
    }
    client = fake_client()
    client.async_get_parcels.return_value = []
    client.business_lines = [["000-1", "Item", "SHIP1", "/progress-tracker/package?x"]]
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    client.restore_business_lines.assert_called_once_with(
        [["000-1", "Item", "SHIP1", "/progress-tracker/package?x"]]
    )

    client.business_lines = [["000-2", "Other", "SHIP2", "/progress-tracker/package?y"]]
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["lines"] == client.business_lines
    # Loaded once, not on every poll.
    client.restore_business_lines.assert_called_once()


async def test_tracking_pages_are_stored_and_restored(hass, hass_storage):
    entry = _entry()
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.business_lines.{entry.entry_id}"
    old = [["000-1", "SHIP1", "1", "/progress-tracker/package?x"]]
    hass_storage[key] = {"version": 1, "key": key, "data": {"track_paths": old}}
    client = fake_client()
    client.async_get_parcels.return_value = []
    client.track_paths = old
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    client.restore_business_lines.assert_called_once_with([])
    client.restore_track_paths.assert_called_once_with(old)

    client.track_paths = [["000-2", "SHIP2", "1", "/progress-tracker/package?y"]]
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {
        "lines": [],
        "track_paths": client.track_paths,
        "final": [],
        "moving": [],
    }
    client.restore_track_paths.assert_called_once()


async def test_shipments_on_their_way_are_stored_and_restored(hass, hass_storage):
    entry = _entry()
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.business_lines.{entry.entry_id}"
    old = [
        [ORDER_ID, "SHIP1", "1", {"shipment_id": "SHIP1"}, "2026-12-06T08:00:00+00:00"]
    ]
    hass_storage[key] = {"version": 1, "key": key, "data": {"moving": old}}
    client = fake_client()
    client.async_get_parcels.return_value = []
    client.moving_shipments = old
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    client.restore_moving_shipments.assert_called_once_with(old)

    client.moving_shipments = []
    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["moving"] == []
    client.restore_moving_shipments.assert_called_once()


async def test_finished_shipments_are_stored_and_restored(hass, hass_storage):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=COUNTRY,
        unique_id=COUNTRY,
        data={"country": COUNTRY, "refresh_token": "token", "device_serial": "SERIAL"},
        options={
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 1,
        },
    )
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.business_lines.{entry.entry_id}"
    older = {
        **delivered_record("AMZNL000000000009"),
        "shipment_id": "SHIPolder01",
        "order_status": "Delivered 1 October",
        "delivered_on": "2026-10-01",
    }
    stored = [
        [ORDER_ID, DELIVERED_SHIPMENT, "1", delivered_record(), True],
        [ORDER_ID, "SHIPolder01", "1", older, True],
    ]
    hass_storage[key] = {"version": 1, "key": key, "data": {"final": stored}}
    client = fake_client()
    client.async_get_parcels.return_value = []
    client.final_shipments = stored
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    client.restore_final_shipments.assert_called_once_with(stored)
    # Only the photo the delivered list shows is worth a page.
    client.limit_photo_rereads.assert_called_once_with(
        {(ORDER_ID, DELIVERED_SHIPMENT, "1")}
    )

    client.final_shipments = stored[:1]
    await coordinator._async_update_data()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["final"] == stored[:1]
    client.restore_final_shipments.assert_called_once()


async def test_the_first_refresh_downloads_photos_without_waiting(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = [delivered_record()]
    client.delivery_photo_url.return_value = FAKE_PHOTO_URL
    fetched = asyncio.Event()

    async def fetch(url):
        await fetched.wait()
        return b"jpeg", "image/jpeg"

    client.async_fetch_photo.side_effect = fetch
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    [photo] = coordinator.photos.values()
    assert photo.content is None

    fetched.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert photo.content == b"jpeg"


# ---------------------------------------------------------------------------
# contents overlay
# ---------------------------------------------------------------------------

COORDINATOR = "custom_components.amazon_orders.account.coordinator"


def _carrier_text(raw: dict, **kwargs) -> dict:
    parcel = normalize_parcel(raw, **kwargs)
    parcel["contents"] = "Carrier text"
    return parcel


async def test_user_contents_overlays_the_carrier_value(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = [active_record()]
    coordinator = AmazonCoordinator(hass, client, entry)

    with patch(f"{COORDINATOR}.normalize_parcel", side_effect=_carrier_text):
        data = await coordinator._async_update_data()
        assert data[0]["contents"] == "Carrier text"

        coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
        data = await coordinator._async_update_data()
        assert data[0]["contents"] == "Running shoes"

        coordinator.contents_store.async_set(ACTIVE_CODE, None)
        data = await coordinator._async_update_data()
        assert data[0]["contents"] == "Carrier text"


async def test_user_contents_reaches_the_delivered_list_and_events(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    coordinator = AmazonCoordinator(hass, client, entry)
    coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")
    delivered = []
    hass.bus.async_listen(f"{DOMAIN}_parcel_delivered", lambda e: delivered.append(e))

    client.async_get_parcels.return_value = [active_record(ACTIVE_CODE)]
    await coordinator._async_update_data()
    client.async_get_parcels.return_value = [delivered_record(ACTIVE_CODE)]
    await coordinator._async_update_data()
    await hass.async_block_till_done()

    assert coordinator.delivered[0]["contents"] == "Running shoes"
    assert delivered[0].data["contents"] == "Running shoes"


async def test_a_parcel_without_a_barcode_gets_no_user_contents(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = [active_record()]
    coordinator = AmazonCoordinator(hass, client, entry)
    coordinator.contents_store.async_set(ACTIVE_CODE, "Running shoes")

    parcel = normalize_parcel(active_record())
    parcel["barcode"] = None

    assert coordinator._apply_contents(parcel)["contents"] == "Example Widget, Blue"


async def test_the_first_refresh_reads_no_older_deliveries_then_catches_up(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = fake_client()
    client.async_get_parcels.return_value = []
    client.catch_up_pending = True
    coordinator = AmazonCoordinator(hass, client, entry)

    await coordinator._async_update_data()
    assert client.async_get_parcels.await_args.kwargs == {"starting": True}

    coordinator.async_catch_up()
    await hass.async_block_till_done()
    assert client.async_get_parcels.await_args.kwargs == {"starting": False}
    await coordinator.async_shutdown()
