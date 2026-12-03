"""Tests for Amazon sensor property logic."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from custom_components.amazon_orders.const import ParcelStatus
from custom_components.amazon_orders.sensor import (
    AmazonAwaitingPickupSensor,
    AmazonDeliveredParcelsSensor,
    AmazonEnRouteToPickupPointSensor,
    AmazonIncomingParcelsSensor,
    AmazonLastUpdateSensor,
    AmazonNextDeliverySensor,
    AmazonNextUpdateSensor,
    AmazonParcelSensor,
)


def _entry(entry_id: str = "e1") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    return entry


def _coordinator(data: list[dict], delivered: list[dict] | None = None) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = data
    coordinator.delivered = delivered if delivered is not None else []
    return coordinator


def _parcel(
    barcode: str,
    status: ParcelStatus = ParcelStatus.IN_TRANSIT,
    pickup: bool = False,
    planned_from: str | None = None,
    planned_to: str | None = None,
) -> dict:
    return {
        "carrier": "Amazon",
        "barcode": barcode,
        "sender": "Sender",
        "receiver": None,
        "contents": None,
        "status": status,
        "pickup": pickup,
        "planned_from": planned_from,
        "planned_to": planned_to,
    }


def test_incoming_counts_and_lists():
    coordinator = _coordinator([_parcel("A"), _parcel("B")])
    sensor = AmazonIncomingParcelsSensor(coordinator, _entry(), lambda _: None, set())
    assert sensor.native_value == 2
    assert len(sensor.extra_state_attributes["parcels"]) == 2


def test_parcel_sensor_status_and_attributes():
    parcel = _parcel("A", status=ParcelStatus.OUT_FOR_DELIVERY)
    sensor = AmazonParcelSensor(_coordinator([parcel]), _entry(), "A")
    assert sensor.native_value == ParcelStatus.OUT_FOR_DELIVERY
    assert sensor.extra_state_attributes["barcode"] == "A"


def test_parcel_sensor_missing_barcode():
    sensor = AmazonParcelSensor(_coordinator([_parcel("A")]), _entry(), "OTHER")
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


def test_next_delivery_picks_earliest():
    coordinator = _coordinator(
        [
            _parcel("A", planned_from="2099-05-02T10:00:00Z"),
            _parcel("B", planned_from="2099-05-01T10:00:00Z"),
        ]
    )
    sensor = AmazonNextDeliverySensor(coordinator, _entry())
    assert sensor.native_value == datetime(2099, 5, 1, 10, 0, tzinfo=timezone.utc)
    assert sensor.extra_state_attributes["barcode"] == "B"


def test_next_delivery_carries_the_contents():
    parcel = _parcel("A", planned_from="2099-05-01T10:00:00Z")
    parcel["contents"] = "Running shoes"
    sensor = AmazonNextDeliverySensor(_coordinator([parcel]), _entry())
    assert sensor.extra_state_attributes["contents"] == "Running shoes"


def test_next_delivery_none_without_moments():
    sensor = AmazonNextDeliverySensor(_coordinator([_parcel("A")]), _entry())
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


def test_next_delivery_skips_unparseable_moment():
    coordinator = _coordinator(
        [
            _parcel("A", planned_from="not-a-date"),
            _parcel("B", planned_from="2099-05-01T10:00:00Z"),
        ]
    )
    sensor = AmazonNextDeliverySensor(coordinator, _entry())
    assert sensor.extra_state_attributes["barcode"] == "B"


def test_en_route_and_awaiting_pickup_split():
    parcels = [
        _parcel("EN_ROUTE", pickup=True),
        _parcel("READY", pickup=True, status=ParcelStatus.AT_PICKUP_POINT),
        _parcel("BACK", pickup=True, status=ParcelStatus.RETURNING),
        _parcel("DONE", pickup=True, status=ParcelStatus.DELIVERED),
        _parcel("HOME"),
    ]
    en_route = AmazonEnRouteToPickupPointSensor(_coordinator(parcels), _entry())
    awaiting = AmazonAwaitingPickupSensor(_coordinator(parcels), _entry())
    assert en_route.unique_id == "e1_en_route_to_pickup_point"
    assert awaiting.unique_id == "e1_awaiting_pickup"
    assert [p["barcode"] for p in en_route.extra_state_attributes["parcels"]] == [
        "EN_ROUTE",
        "DONE",
    ]
    assert [p["barcode"] for p in awaiting.extra_state_attributes["parcels"]] == [
        "READY"
    ]
    assert en_route.native_value == 2
    assert awaiting.native_value == 1


def test_pickup_sensors_zero_without_data():
    coordinator = _coordinator([])
    coordinator.data = None
    assert AmazonEnRouteToPickupPointSensor(coordinator, _entry()).native_value == 0
    assert AmazonAwaitingPickupSensor(coordinator, _entry()).native_value == 0


def test_delivered_sensor():
    coordinator = _coordinator(
        [], delivered=[_parcel("D", status=ParcelStatus.DELIVERED)]
    )
    sensor = AmazonDeliveredParcelsSensor(coordinator, _entry())
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["parcels"][0]["barcode"] == "D"


def test_last_update_sensor():
    coordinator = _coordinator([])
    moment = datetime(2026, 6, 30, 12, 0, tzinfo=timezone.utc)
    coordinator.last_success_time = moment
    sensor = AmazonLastUpdateSensor(coordinator, _entry())
    assert sensor.native_value == moment


def _in(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def test_next_delivery_skips_a_window_that_has_ended():
    stale = _parcel("A", planned_from=_in(days=-3), planned_to=_in(days=-2))
    moment_only = _parcel("B", planned_from=_in(hours=-2))
    sensor = AmazonNextDeliverySensor(
        _coordinator([stale, moment_only, _parcel("C", planned_from=_in(days=2))]),
        _entry(),
    )
    assert sensor.extra_state_attributes["barcode"] == "C"


def test_next_delivery_keeps_a_window_that_is_still_running():
    running = _parcel("A", planned_from=_in(hours=-1), planned_to=_in(hours=2))
    sensor = AmazonNextDeliverySensor(_coordinator([running]), _entry())
    assert sensor.extra_state_attributes["barcode"] == "A"


def test_next_update_sensor_estimates_schedule_and_distinguishes_pause():
    """Publish an account-specific estimate without hiding an unsuccessful poll."""
    coordinator = _coordinator([])
    entry = _entry()
    entry.pref_disable_polling = False
    coordinator.last_update_success = True
    moment = datetime(2026, 6, 30, 0, 0, tzinfo=timezone.utc)
    coordinator.last_success_time = moment
    coordinator.update_interval = timedelta(minutes=31)
    sensor = AmazonNextUpdateSensor(coordinator, entry)
    assert sensor.unique_id == f"{entry.entry_id}_next_update"
    assert sensor.translation_key == "next_update"
    assert sensor.native_value == moment + timedelta(minutes=31)
    assert sensor.extra_state_attributes == {"poll_paused": False}
    coordinator.update_interval = timedelta(hours=6)
    assert sensor.native_value == moment + timedelta(hours=6)
    assert sensor.extra_state_attributes == {"poll_paused": False}
    entry.pref_disable_polling = True
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": True}
    entry.pref_disable_polling = False
    coordinator.update_interval = None
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": True}
    coordinator.update_interval = timedelta(minutes=31)
    coordinator.last_success_time = None
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"poll_paused": False}
    coordinator.last_success_time = moment
    coordinator.last_update_success = False
    assert not sensor.available
