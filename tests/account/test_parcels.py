"""Tests for the pure parcel-mapping helpers.

These need no Home Assistant instance — ``parcels.py`` is free of I/O so the
carrier-specific mapping can be tested as plain functions.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_orders.account.pages import header_carrier_code
from custom_components.amazon_orders.account.parcels import (
    apply_delivered_filter,
    build_history,
    map_event_status,
    normalize_parcel,
    parse_iso,
    resolve_status,
    sort_parcels_by_ts,
    tracking_url,
)
from custom_components.amazon_orders.const import (
    CAPABILITIES,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DOMAIN,
    KNOWN_CAPABILITIES,
    PENDING_CAPABILITIES,
    ParcelStatus,
)

from ..payloads import (
    ACTIVE_CODE,
    DELIVERED_CODE,
    active_record,
    delivered_record,
    event,
    in_transit_record,
    untracked_record,
)

# ---------------------------------------------------------------------------
# status resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Package arrived at an Amazon facility", ParcelStatus.IN_TRANSIT),
        ("Package departed an Amazon facility", ParcelStatus.IN_TRANSIT),
        ("Parcel arrived at a carrier facility", ParcelStatus.IN_TRANSIT),
        ("Package left the courier facility", ParcelStatus.IN_TRANSIT),
        ("Out for delivery", ParcelStatus.OUT_FOR_DELIVERY),
        ("Delivered to customer", ParcelStatus.DELIVERED),
        ("Delivered to letterbox", ParcelStatus.DELIVERED),
        ("Package arrived at the final delivery station", ParcelStatus.IN_TRANSIT),
        ("  OUT FOR DELIVERY ", ParcelStatus.OUT_FOR_DELIVERY),
        # en, amazon.com's timeline for a USPS parcel (#69)
        ("Package left the shipper facility", ParcelStatus.IN_TRANSIT),
        ("Package left an Amazon facility.", ParcelStatus.IN_TRANSIT),
        ("Package arrived at a carrier facility.", ParcelStatus.IN_TRANSIT),
        (
            "Package being processed at carrier facility.",
            ParcelStatus.IN_TRANSIT,
        ),
        ("Package is out for delivery.", ParcelStatus.OUT_FOR_DELIVERY),
        # en, amazon.com's own fleet (#83)
        ("Driver is nearby and arriving soon", ParcelStatus.OUT_FOR_DELIVERY),
        ("Package delayed in transit", ParcelStatus.IN_TRANSIT),
        (
            "Package delivered near the front door or porch.",
            ParcelStatus.DELIVERED,
        ),
        ("Package delivered to the mailroom.", ParcelStatus.DELIVERED),
        # en, amazon.com (#100)
        ("Delivery appointment scheduled", ParcelStatus.IN_TRANSIT),
        # nl, from an amazon.com.be tracking page
        ("Je pakket is aangekomen bij een Amazon-faciliteit", ParcelStatus.IN_TRANSIT),
        ("Je pakket heeft een Amazon-faciliteit verlaten", ParcelStatus.IN_TRANSIT),
        ("Pakket aangekomen bij het laatste bezorgstation", ParcelStatus.IN_TRANSIT),
        ("Uit voor levering", ParcelStatus.OUT_FOR_DELIVERY),
        ("Bezorgd in brievenbus", ParcelStatus.DELIVERED),
        # nl, an amazon.nl delivery the customer rescheduled with the courier
        ("Pakket aangekomen bij transportdienst.", ParcelStatus.IN_TRANSIT),
        # nl, an amazon.com.be parcel handed to the courier
        (
            "Het pakket dat wordt verwerkt bij de transportdienst.",
            ParcelStatus.IN_TRANSIT,
        ),
        ("Bezorgafspraak gepland", ParcelStatus.IN_TRANSIT),
        (
            "Klant heeft de levering van de zending opnieuw gepland met de"
            " vervoerder. Pakket wordt nu geleverd op de afgesproken datum.",
            ParcelStatus.IN_TRANSIT,
        ),
        # The one message Amazon ends with a full stop.
        (
            "Het pakket heeft de verzendingsfaciliteit verlaten.",
            ParcelStatus.IN_TRANSIT,
        ),
    ],
)
def test_event_messages_map_to_canonical_statuses(message, expected):
    assert map_event_status(message) == expected


def test_event_status_missing_and_unmapped_are_none():
    """History keeps ``null`` rather than ``unknown`` so consumers can tell
    "no mapping" from "mapped to unknown"."""
    assert map_event_status(None) is None
    assert map_event_status("Teleported to the moon") is None


def test_unmapped_event_warns_only_once(caplog):
    map_event_status("Teleported to the moon")
    map_event_status("Teleported to the moon")
    assert caplog.text.count("Teleported to the moon") == 1
    assert "issues/new" in caplog.text


def test_delivered_milestone_wins_over_the_timeline():
    raw = delivered_record()
    raw["events"] = [event("2026-10-03T08:05:00+02:00", "Out for delivery")]
    assert resolve_status(raw) is ParcelStatus.DELIVERED


def test_unmapped_milestone_falls_back_to_the_newest_mappable_event(caplog):
    """The band-ordering trap: an unseen milestone name must not hide a
    perfectly good timeline, but is still reported once so the map can grow."""
    raw = active_record()
    raw["milestone"] = "SOMETHING_UNSEEN"
    raw["events"] = [
        event("2026-10-03T08:05:00+02:00", "Out for delivery"),
        event("2026-10-03T09:00:00+02:00", "A message we have never seen"),
    ]
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY
        assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY
    assert caplog.text.count("milestone=SOMETHING_UNSEEN") == 1


def test_delivered_short_status_resolves_without_milestone_or_timeline():
    raw = untracked_record()
    raw["order_status"] = "Something unseen"
    raw["page_state"] = {"shortStatus": "DELIVERED"}
    assert resolve_status(raw) is ParcelStatus.DELIVERED


def test_picked_up_short_status_is_delivered_without_a_warning(caplog):
    raw = untracked_record()
    raw["order_status"] = "Something unseen"
    raw["page_state"] = {"shortStatus": "PICKED_UP"}
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.DELIVERED
    assert "short_status=PICKED_UP" not in caplog.text


def test_unmapped_short_status_falls_back_and_is_reported_once(caplog):
    raw = active_record()
    raw["milestone"] = None
    raw["page_state"] = {"shortStatus": "SOMETHING_UNSEEN"}
    raw["events"] = [event("2026-10-03T08:05:00+02:00", "Out for delivery")]
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY
        assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY
    assert caplog.text.count("short_status=SOMETHING_UNSEEN") == 1


@pytest.mark.parametrize(
    "milestone,short_status,expected",
    [
        ("ORDERED", None, ParcelStatus.REGISTERED),
        ("SHIPPED", None, ParcelStatus.IN_TRANSIT),
        ("OUT_FOR_DELIVERY", None, ParcelStatus.OUT_FOR_DELIVERY),
        (None, "ORDER_PLACED", ParcelStatus.REGISTERED),
        (None, "IN_TRANSIT", ParcelStatus.IN_TRANSIT),
        (None, "OUT_FOR_DELIVERY", ParcelStatus.OUT_FOR_DELIVERY),
        # #81: amazon.fr, a parcel waiting at a pickup point.
        (None, "AVAILABLE_FOR_PICKUP", ParcelStatus.AT_PICKUP_POINT),
    ],
)
def test_observed_milestones_and_short_statuses_resolve_silently(
    milestone, short_status, expected, caplog
):
    raw = untracked_record()
    raw["order_status"] = "Something unseen"
    raw["milestone"] = milestone
    raw["page_state"] = {"shortStatus": short_status} if short_status else {}
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is expected
    assert caplog.text == ""


def test_newest_mappable_event_decides_not_the_oldest():
    raw = in_transit_record()
    raw["milestone"] = None
    raw["events"] = [
        event("2026-10-03T02:55:00+02:00", "Parcel arrived at a carrier facility"),
        event("2026-10-03T08:05:00+02:00", "Out for delivery"),
    ]
    assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY


def test_order_text_resolves_a_shipment_without_a_tracking_page():
    assert resolve_status(untracked_record()) is ParcelStatus.REGISTERED
    raw = untracked_record()
    raw["order_status"] = "Delivered 3 October"
    assert resolve_status(raw) is ParcelStatus.DELIVERED


def test_nothing_mappable_is_unknown_with_one_warning(caplog):
    raw = untracked_record()
    raw["order_status"] = "Something unseen 7 October"
    raw["milestone"] = "SOMETHING_UNSEEN"
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
    assert caplog.text.count("Unrecognised Amazon status") == 1
    assert "SOMETHING_UNSEEN" in caplog.text
    # Digits are stripped, so a moving date cannot make the warning repeat.
    assert "Something unseen #" in caplog.text
    assert "issues/new" in caplog.text


def test_a_late_delivery_line_is_in_transit_and_asks_for_confirmation(caplog):
    raw = untracked_record()
    raw["order_status"] = "Your delivery is taking longer than expected"
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.IN_TRANSIT
    assert "not seen confirmed" in caplog.text


def test_a_line_with_no_status_text_and_no_tracking_is_unknown_not_registered(caplog):
    """The #1 failure mode: unreadable text must not become a parcel on its way."""
    raw = untracked_record()
    raw["order_status"] = None
    raw["placed_on"] = "2026-12-03"
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
    assert caplog.text.count("Amazon order placed 2026-12-03 (1 item)") == 1
    assert "issues/new" in caplog.text


def test_each_empty_line_names_its_own_order_without_ids_or_titles(caplog):
    """#93: two empty lines read alike, so each one says which order it is."""
    first = untracked_record()
    first["order_status"] = None
    first["order_id"] = "302-1111111-1111111"
    second = untracked_record()
    second["order_status"] = None
    second["order_id"] = "302-2222222-2222222"
    second["items"] = ["A", "B"]
    with caplog.at_level(logging.WARNING):
        assert resolve_status(first) is ParcelStatus.UNKNOWN
        assert resolve_status(second) is ParcelStatus.UNKNOWN
    assert "placed on an unreadable date (1 item)" in caplog.text
    assert "placed on an unreadable date (2 items)" in caplog.text
    assert "302-" not in caplog.text
    assert "Example Widget" not in caplog.text


def test_unseen_wording_with_no_tracking_is_unknown_and_reported_masked(caplog):
    raw = untracked_record()
    raw["order_status"] = "Preparing 3 items"
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
        assert resolve_status(raw) is ParcelStatus.UNKNOWN
    assert caplog.text.count("Preparing # items") == 1
    assert "issues/new" in caplog.text


def test_only_recognised_not_yet_dispatched_text_is_registered(caplog):
    with caplog.at_level(logging.WARNING):
        assert resolve_status(untracked_record()) is ParcelStatus.REGISTERED
    # Plausible wording: resolved, but reported once for confirmation.
    assert caplog.text.count("Not Yet Dispatched") == 1
    assert "confirm" in caplog.text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Shipped", ParcelStatus.IN_TRANSIT),
        ("Dispatched 3 October", ParcelStatus.IN_TRANSIT),
        ("Arriving tomorrow", ParcelStatus.IN_TRANSIT),
        ("Delivered 3 October", ParcelStatus.DELIVERED),
        ("Livré : 7 octobre", ParcelStatus.DELIVERED),
        ("Livré aujourd'hui", ParcelStatus.DELIVERED),
        # #58: collected from an Amazon Locker.
        ("Prélevé le 20 novembre", ParcelStatus.DELIVERED),
        # #116: amazon.nl, collected from a DHL pickup point.
        ("Opgehaald op 6 november", ParcelStatus.DELIVERED),
        # #48: amazon.es.
        ("Entregado el 21 de noviembre", ParcelStatus.DELIVERED),
        ("Llegará el 27 de noviembre", ParcelStatus.IN_TRANSIT),
        (
            "Arrive aujourd'hui dans la tranche horaire suivante : 14:00 - 16:30",
            ParcelStatus.OUT_FOR_DELIVERY,
        ),
    ],
)
def test_confirmed_order_text_resolves_silently(text, expected, caplog):
    raw = untracked_record()
    raw["order_status"] = text
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is expected
    assert caplog.text == ""


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Out for delivery", ParcelStatus.OUT_FOR_DELIVERY),
        ("Verwacht 3 oktober", ParcelStatus.IN_TRANSIT),
        ("En reparto", ParcelStatus.OUT_FOR_DELIVERY),
        ("Nog niet verzonden", ParcelStatus.REGISTERED),
    ],
)
def test_plausible_order_text_resolves_with_one_confirmation_warning(
    text, expected, caplog
):
    raw = untracked_record()
    raw["order_status"] = text
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is expected
        assert resolve_status(raw) is expected
    assert caplog.text.count("confirm it is right") == 1
    assert "#" in caplog.text or "#" not in text
    assert "issues/new" in caplog.text


def test_a_confirmed_german_delivered_line_asks_for_no_confirmation(caplog):
    # The reporter of #27 confirmed their "Zugestellt: <date>" lines really
    # were delivered, so the wording no longer asks to be confirmed.
    raw = untracked_record()
    raw["order_status"] = "Zugestellt: 2. November"
    with caplog.at_level(logging.WARNING):
        assert resolve_status(raw) is ParcelStatus.DELIVERED
    assert "confirm it is right" not in caplog.text


def test_the_confirmation_warning_masks_digits(caplog):
    raw = untracked_record()
    raw["order_status"] = "Verwacht 3 oktober"
    with caplog.at_level(logging.WARNING):
        resolve_status(raw)
    assert "Verwacht # oktober" in caplog.text
    assert "Verwacht 3" not in caplog.text


def test_skip_wording_is_not_a_status():
    raw = untracked_record()
    raw["order_status"] = "Cancelled"
    assert resolve_status(raw) is ParcelStatus.UNKNOWN


def test_any_delivered_message_counts_as_delivery():
    raw = in_transit_record()
    raw["milestone"] = None
    raw["events"] = [event("2026-10-03T08:05:00+02:00", "Delivered to a neighbour")]
    assert resolve_status(raw) is ParcelStatus.DELIVERED


def test_events_without_a_message_are_skipped_in_resolution():
    raw = in_transit_record()
    raw["milestone"] = None
    raw["events"] = [
        {"timestamp": "2026-10-03T09:00:00+02:00"},
        event("2026-10-03T08:05:00+02:00", "Out for delivery"),
    ]
    assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY


def test_resolution_tolerates_malformed_events():
    raw = in_transit_record()
    raw["milestone"] = None
    raw["events"] = ["junk", {"timestamp": "bad", "message": "Out for delivery"}]
    assert resolve_status(raw) is ParcelStatus.OUT_FOR_DELIVERY


# ---------------------------------------------------------------------------
# timestamp helper
# ---------------------------------------------------------------------------


def test_parse_iso_handles_z_naive_and_garbage():
    assert parse_iso("2026-04-29T13:12:42Z").tzinfo is not None
    # A naive value is assumed UTC so mixed lists still sort.
    assert parse_iso("2026-04-29T13:12:42").tzinfo == timezone.utc
    assert parse_iso("not-a-date") is None
    assert parse_iso(None) is None


# ---------------------------------------------------------------------------
# build_history
# ---------------------------------------------------------------------------


def test_build_history_orders_oldest_to_newest():
    history = build_history(delivered_record()["events"])
    assert len(history) == 4
    assert history[0]["raw_status"] == "Package left the courier facility"
    assert history[0]["status"] == ParcelStatus.IN_TRANSIT
    assert history[-1]["status"] == ParcelStatus.DELIVERED
    assert set(history[0]) == {"timestamp", "status", "raw_status"}


def test_build_history_caps_to_max_events():
    events = [
        event(f"2026-04-{day:02d}T10:00:00+00:00", "Out for delivery")
        for day in range(1, 26)
    ]
    assert len(build_history(events, max_events=20)) == 20
    assert len(build_history(events)) == 20


def test_build_history_handles_missing_and_malformed():
    assert build_history(None) == []
    assert build_history([{"message": "Out for delivery"}]) == []  # no timestamp
    assert build_history(["not-a-dict"]) == []


def test_build_history_keeps_unparseable_timestamp_last():
    history = build_history(
        [
            event("2026-04-24T10:00:00+00:00", "Out for delivery"),
            event("not-a-date", "Delivered to customer"),
        ]
    )
    assert [entry["raw_status"] for entry in history] == [
        "Out for delivery",
        "Delivered to customer",
    ]


def test_unmapped_history_message_keeps_null_status(caplog):
    history = build_history([event("2026-04-24T10:00:00+00:00", "Something new")])
    assert history[0]["status"] is None
    assert history[0]["raw_status"] == "Something new"


# ---------------------------------------------------------------------------
# normalize_parcel — the canonical contract
# ---------------------------------------------------------------------------

CANONICAL_KEYS = [
    "carrier",
    "barcode",
    "sender",
    "receiver",
    "contents",
    "status",
    "raw_status",
    "delivered",
    "delivered_at",
    "planned_from",
    "planned_to",
    "pickup",
    "pickup_point",
    "url",
    "weight",
    "dimensions",
    "history",
    "raw",
    "extra",
]


def test_normalize_publishes_exactly_the_canonical_keys():
    """The aggregator and cross-carrier dashboards depend on this key set."""
    assert list(normalize_parcel(delivered_record())) == CANONICAL_KEYS


def test_capabilities_are_known_values():
    """A typo here would silently misreport this carrier on the docs site."""
    assert CAPABILITIES <= KNOWN_CAPABILITIES
    assert PENDING_CAPABILITIES <= KNOWN_CAPABILITIES


def test_a_capability_is_never_both_populated_and_pending():
    """The docs site would have to pick one; "awaiting data" must not hide a confirmed field."""
    assert not CAPABILITIES & PENDING_CAPABILITIES


def test_capabilities_match_what_normalize_parcel_actually_returns():
    """Every declared capability comes true; every other field stays ``None``."""
    delivered = normalize_parcel(delivered_record())
    active = normalize_parcel(active_record())
    with_history = normalize_parcel(delivered_record(), include_history=True)

    if "url" in CAPABILITIES:
        assert delivered["url"] is not None
    if "history" in CAPABILITIES:
        assert with_history["history"] is not None
    for field, flag in (
        ("weight", "weight"),
        ("dimensions", "dimensions"),
        ("pickup_point", "pickup_point"),
    ):
        if flag not in CAPABILITIES:
            assert delivered[field] is None and active[field] is None
    assert "delivery_window" in CAPABILITIES
    windowed = active_record()
    windowed["delivery_window"] = [
        "2026-10-24T14:00:00+02:00",
        "2026-10-24T16:30:00+02:00",
    ]
    assert normalize_parcel(windowed)["planned_from"] == "2026-10-24T14:00:00+02:00"
    assert normalize_parcel(windowed)["planned_to"] == "2026-10-24T16:30:00+02:00"
    # A record without a predicted window keeps both null.
    assert active["planned_from"] is None and active["planned_to"] is None


def test_a_delivered_parcel_drops_its_stale_window():
    raw = delivered_record()
    raw["delivery_window"] = [
        "2026-10-03T14:00:00+02:00",
        "2026-10-03T16:30:00+02:00",
    ]
    parcel = normalize_parcel(raw)
    assert parcel["planned_from"] is None and parcel["planned_to"] is None


def test_guessed_la_poste_is_named_and_handed_off_like_a_real_code():
    raw = in_transit_record("6A00000000001")
    raw["carrier_code"] = "LA_POSTE"
    assert normalize_parcel(raw)["carrier"] == "La Poste"


def test_normalize_delivered_parcel():
    parcel = normalize_parcel(delivered_record())
    assert parcel["carrier"] == "Dragonfly"
    assert parcel["barcode"] == DELIVERED_CODE
    assert parcel["sender"] is None
    assert parcel["receiver"] is None
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["raw_status"] == "Delivered to customer"
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-10-03T10:36:00+02:00"
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None
    assert parcel["pickup"] is False
    assert parcel["pickup_point"] is None
    assert parcel["url"].startswith(
        "https://www.amazon.nl/-/en/gp/your-account/ship-track?"
    )
    assert parcel["weight"] is None
    assert parcel["dimensions"] is None
    assert parcel["history"] is None  # opt-in, default off


def test_normalize_history_is_opt_in():
    parcel = normalize_parcel(delivered_record(), include_history=True)
    assert len(parcel["history"]) == 4
    assert parcel["history"][0]["status"] == ParcelStatus.IN_TRANSIT


def test_normalize_active_parcel():
    parcel = normalize_parcel(active_record())
    assert parcel["barcode"] == ACTIVE_CODE
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw_status"] == "Out for delivery"
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None


def test_normalize_untracked_shipment_keys_on_the_shipment():
    parcel = normalize_parcel(untracked_record())
    assert parcel["carrier"] == "Amazon"
    assert parcel["barcode"] == "SHIPnotrack1"
    assert parcel["status"] == ParcelStatus.REGISTERED
    assert parcel["raw_status"] == "Not Yet Dispatched"
    assert parcel["url"].startswith("https://www.amazon.nl/-/en/your-orders/pop")
    assert parcel["raw"]["barcode_source"] == "shipment_key"


def test_shipment_key_includes_the_package_when_it_is_not_the_first():
    raw = untracked_record()
    raw["package_id"] = "2"
    assert normalize_parcel(raw)["barcode"] == "SHIPnotrack1-2"
    raw["shipment_id"] = None
    assert normalize_parcel(raw)["barcode"] is None


async def test_delivered_without_events_uses_the_order_line_day(hass):
    # The day is the user's: midnight in Home Assistant's zone, never UTC.
    await hass.config.async_set_time_zone("Europe/Paris")
    raw = untracked_record()
    raw["order_status"] = "Delivered 3 October"
    raw["delivered_on"] = "2026-10-03"
    parcel = normalize_parcel(raw)
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2026-10-03T00:00:00+02:00"
    raw["delivered_on"] = None
    assert normalize_parcel(raw)["delivered_at"] is None
    raw["delivered_on"] = "not a day"
    assert normalize_parcel(raw)["delivered_at"] is None


async def test_delivered_without_events_uses_the_order_line_time(hass):
    # #62: amazon.com's "Delivered on November 25 at 9:02 PM".
    await hass.config.async_set_time_zone("America/Chicago")
    raw = untracked_record()
    raw["order_status"] = "Delivered on November 25 at 9:02 PM"
    raw["delivered_on"] = "2026-11-25"
    raw["delivered_time"] = "21:02"
    assert normalize_parcel(raw)["delivered_at"] == "2026-11-25T21:02:00-06:00"
    raw["delivered_time"] = "garbage"
    assert normalize_parcel(raw)["delivered_at"] == "2026-11-25T00:00:00-06:00"


async def test_a_parcel_delivered_today_by_its_card_stays_in_the_last_day(hass):
    await hass.config.async_set_time_zone("Europe/Paris")
    raw = untracked_record()
    raw["order_status"] = "Livré aujourd'hui"
    raw["delivered_on"] = dt_util.now().date().isoformat()
    parcel = normalize_parcel(raw)
    assert parse_iso(parcel["delivered_at"]) <= dt_util.now()
    assert apply_delivered_filter([parcel], _entry("days", 1)) == [parcel]


def test_delivered_at_is_the_newest_delivered_event():
    raw = delivered_record()
    raw["events"].append(event("2026-10-04T09:00:00+02:00", "Delivered to customer"))
    assert normalize_parcel(raw)["delivered_at"] == "2026-10-04T09:00:00+02:00"


def test_carrier_names(caplog):
    raw = active_record()
    raw["carrier_code"] = "DHL_CONNECT"
    assert normalize_parcel(raw)["carrier"] == "DHL"
    assert "DHL_CONNECT" not in caplog.text
    raw["carrier_code"] = "COLIS_PRIVE_BELU"
    assert normalize_parcel(raw)["carrier"] == "Colis Privé"
    raw["carrier_code"] = "DPDDE"
    assert normalize_parcel(raw)["carrier"] == "DPD"
    raw["carrier_code"] = "DPD"
    assert normalize_parcel(raw)["carrier"] == "DPD"
    raw["carrier_code"] = "Amazon"
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    # Amazon's casing of a code varies; the name is the carrier's own spelling.
    for code in ("BPOST", "Bpost", "bpost"):
        raw["carrier_code"] = code
        assert normalize_parcel(raw)["carrier"] == "bpost"
    raw["carrier_code"] = "USPS"
    assert normalize_parcel(raw)["carrier"] == "USPS"
    raw["carrier_code"] = "DEUTSCHE_POST"
    assert normalize_parcel(raw)["carrier"] == "Deutsche Post"
    raw["carrier_code"] = "Equick"
    assert normalize_parcel(raw)["carrier"] == "Equick"
    raw["carrier_code"] = "POSTE_ITALIANE"
    assert normalize_parcel(raw)["carrier"] == "Poste Italiane"
    raw["carrier_code"] = "YunExpress"
    assert normalize_parcel(raw)["carrier"] == "YunExpress"
    raw["carrier_code"] = "Chukou1"
    assert normalize_parcel(raw)["carrier"] == "Chukou1"
    raw["carrier_code"] = "Airmee"
    assert normalize_parcel(raw)["carrier"] == "Airmee"
    raw["carrier_code"] = header_carrier_code("Delivery By Royal Mail")
    assert normalize_parcel(raw)["carrier"] == "Royal Mail"
    assert "carrier_code=" not in caplog.text
    raw["carrier_code"] = "SOME_NEW_CARRIER"
    assert normalize_parcel(raw)["carrier"] == "Some New Carrier"
    assert normalize_parcel(raw)["carrier"] == "Some New Carrier"
    assert caplog.text.count("SOME_NEW_CARRIER") == 1
    assert "issues/new" in caplog.text
    raw["carrier_code"] = None
    assert normalize_parcel(raw)["carrier"] == "Amazon"


def test_unread_carrier_header_is_reported_once(caplog):
    raw = active_record()
    raw["carrier_code"] = None
    raw["carrier_header"] = "Bezorgd door Testcarrier 12"
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    assert caplog.text.count("Bezorgd door Testcarrier #") == 1
    assert "Testcarrier 12" not in caplog.text
    assert "issues/new" in caplog.text


def test_generic_carrier_header_is_not_reported_as_unreadable(caplog):
    raw = active_record()
    raw["carrier_code"] = None
    raw["carrier_header"] = "Delivery info"
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    raw["carrier_header"] = "Lieferinformationen"  # amazon.de, #53
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    raw["carrier_header"] = "Bezorginfo"  # amazon.nl, #70
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    raw["carrier_header"] = "Informazioni di consegna"  # amazon.it
    assert normalize_parcel(raw)["carrier"] == "Amazon"
    assert "could not read" not in caplog.text


def test_tracked_shipment_without_any_carrier_is_reported_once(caplog):
    raw = active_record()
    raw["carrier_code"] = None
    raw["carrier_header"] = None
    tracking_id, raw["tracking_id"] = raw["tracking_id"], None
    normalize_parcel(raw)
    assert "named no delivery carrier" not in caplog.text

    raw["tracking_id"] = tracking_id
    raw["milestone"] = "ORDERED"
    normalize_parcel(raw)
    assert "named no delivery carrier" not in caplog.text

    raw["milestone"] = "SHIPPED"
    normalize_parcel(raw)
    normalize_parcel(raw)
    assert caplog.text.count("named no delivery carrier") == 1


def test_raw_status_falls_back_to_the_order_line_then_the_milestone():
    raw = delivered_record()
    raw["events"] = []
    assert normalize_parcel(raw)["raw_status"] == "Delivered 3 October"
    raw["order_status"] = None
    assert normalize_parcel(raw)["raw_status"] == "DELIVERED"


def test_normalize_keeps_the_full_raw_record():
    raw = active_record()
    assert normalize_parcel(raw)["raw"] is raw


def test_tracking_url_accepts_absolute_and_missing_paths():
    assert (
        tracking_url({"track_path": "https://example.test/x"})
        == "https://example.test/x"
    )
    assert tracking_url({}) is None


# ---------------------------------------------------------------------------
# sort_parcels_by_ts
# ---------------------------------------------------------------------------


def test_sort_parcels_ascending_puts_unparseable_last():
    parcels = [
        {"barcode": "a", "planned_from": "2026-05-02T10:00:00Z"},
        {"barcode": "b", "planned_from": None},
        {"barcode": "c", "planned_from": "2026-05-01T10:00:00Z"},
    ]
    ordered = [p["barcode"] for p in sort_parcels_by_ts(parcels, "planned_from")]
    assert ordered == ["c", "a", "b"]


def test_sort_parcels_descending_still_puts_unparseable_last():
    parcels = [
        {"barcode": "a", "delivered_at": "2026-05-02T10:00:00Z"},
        {"barcode": "b", "delivered_at": "nonsense"},
        {"barcode": "c", "delivered_at": "2026-05-01T10:00:00Z"},
    ]
    ordered = [
        p["barcode"]
        for p in sort_parcels_by_ts(parcels, "delivered_at", descending=True)
    ]
    assert ordered == ["a", "c", "b"]


# ---------------------------------------------------------------------------
# apply_delivered_filter
# ---------------------------------------------------------------------------


def _entry(filter_type: str, amount: int) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_DELIVERED_FILTER_TYPE: filter_type,
            CONF_DELIVERED_FILTER_AMOUNT: amount,
        },
        unique_id=DOMAIN,
    )


def _delivered_pair() -> list[dict]:
    now = datetime.now(timezone.utc)
    return [
        {"barcode": "RECENT", "delivered_at": (now - timedelta(days=1)).isoformat()},
        {"barcode": "OLD", "delivered_at": (now - timedelta(days=30)).isoformat()},
    ]


def test_delivered_filter_by_days():
    kept = apply_delivered_filter(_delivered_pair(), _entry("days", 7))
    assert [p["barcode"] for p in kept] == ["RECENT"]


def test_delivered_filter_by_count():
    parcels = _delivered_pair()
    assert apply_delivered_filter(parcels, _entry("parcels", 1)) == parcels[:1]


def test_delivered_filter_keeps_unparseable_timestamp():
    """Better to show a parcel with a broken date than to silently drop it."""
    parcels = [{"barcode": "WEIRD", "delivered_at": "nonsense"}]
    assert apply_delivered_filter(parcels, _entry("days", 7)) == parcels


@pytest.mark.parametrize(
    "message,status",
    [
        (
            "Das Paket ist an einem Amazon-Standort eingetroffen.",
            ParcelStatus.IN_TRANSIT,
        ),
        ("Das Paket hat einen Amazon-Standort verlassen.", ParcelStatus.IN_TRANSIT),
        ("Paket ist in der letzten Lieferstation angekommen", ParcelStatus.IN_TRANSIT),
        (
            "Paket hat die Einrichtung des Versandunternehmers verlassen",
            ParcelStatus.IN_TRANSIT,
        ),
        ("Sendung wird zugestellt.", ParcelStatus.OUT_FOR_DELIVERY),
        ("Im Briefkasten hinterlegt", ParcelStatus.DELIVERED),
        (
            "Lieferung in der Nähe von Haustür oder Veranda abgelegt",
            ParcelStatus.DELIVERED,
        ),
        ("Die Sendung wurde vom Empfänger abgeholt.", ParcelStatus.DELIVERED),
        ("Zugestellt", ParcelStatus.DELIVERED),
    ],
)
def test_german_timeline_messages_are_mapped(message, status):
    assert map_event_status(message) is status


@pytest.mark.parametrize(
    "message,status",
    [
        ("Le colis a quitté les locaux de l'expéditeur", ParcelStatus.IN_TRANSIT),
        # The page ends this one with a newline.
        (
            "Le colis est arrivé à l'agence de livraison finale\n",
            ParcelStatus.IN_TRANSIT,
        ),
        ("En cours de livraison", ParcelStatus.OUT_FOR_DELIVERY),
        ("Livré", ParcelStatus.DELIVERED),
        ("Livré à un voisin", ParcelStatus.DELIVERED),
    ],
)
def test_french_timeline_messages_are_mapped(message, status):
    assert map_event_status(message) is status


def test_a_curly_apostrophe_in_the_timeline_is_mapped():
    assert (
        map_event_status("Le colis a quitté les locaux de l’expéditeur")
        is ParcelStatus.IN_TRANSIT
    )


def _untrackable_record(days_ago: int) -> dict:
    raw = untracked_record()
    raw["order_status"] = "Unterwegs"
    raw["page_state"] = {
        "shortStatus": "IN_TRANSIT",
        "exceptionStateIdentifier": "UNTRACKABLE_STILL_EXPECTED_DELIVERED",
    }
    raw["promised_on"] = (dt_util.now().date() - timedelta(days=days_ago)).isoformat()
    return raw


@pytest.mark.parametrize("days_ago", [-2, 0, 3])
def test_untrackable_shipment_stays_in_transit_within_its_grace(days_ago):
    parcel = normalize_parcel(_untrackable_record(days_ago))
    assert parcel["status"] is ParcelStatus.IN_TRANSIT
    assert parcel["delivered_at"] is None


async def test_untrackable_shipment_counts_as_delivered_on_its_promised_day(hass):
    await hass.config.async_set_time_zone("Europe/Berlin")
    raw = _untrackable_record(4)
    parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert (
        parcel["delivered_at"]
        == dt_util.start_of_local_day(
            datetime.fromisoformat(raw["promised_on"]).date()
        ).isoformat()
    )


def test_untrackable_shipment_past_its_promise_counts_as_delivered():
    # #108: Amazon flags the promised day as passed and reads "UNTRACKABLE".
    raw = _untrackable_record(64)
    raw["order_status"] = "Était prévu le 8 octobre"
    raw["page_state"] = {
        "shortStatus": "UNTRACKABLE",
        "exceptionStateIdentifier": "UNTRACKABLE_POST_PROMISED_DELIVERY_DATE",
    }
    parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["delivered_at"] is not None


def test_untrackable_shipment_without_a_promised_day_stays_in_transit():
    raw = _untrackable_record(10)
    raw["promised_on"] = None
    assert resolve_status(raw) is ParcelStatus.IN_TRANSIT


def test_a_late_promise_alone_is_not_delivered():
    raw = _untrackable_record(10)
    raw["page_state"]["exceptionStateIdentifier"] = "NOT_APPLICABLE"
    assert resolve_status(raw) is ParcelStatus.IN_TRANSIT


def test_contents_joins_the_order_line_titles():
    record = delivered_record()
    record["items"] = ["Blue widget, large", " Red  widget ", "", "Blue widget, large"]
    assert normalize_parcel(record)["contents"] == "Blue widget, large; Red widget"
    assert record["items"][0] == "Blue widget, large"


def test_contents_of_one_item_is_its_title():
    record = delivered_record()
    record["items"] = ["Example Widget, Blue"]
    assert normalize_parcel(record)["contents"] == "Example Widget, Blue"


def test_contents_is_cut_at_the_cap():
    record = delivered_record()
    record["items"] = ["x" * 100, "y" * 100]
    assert len(normalize_parcel(record)["contents"]) <= 120


@pytest.mark.parametrize("items", [[], [""], None, "Widget", 5])
def test_contents_is_none_without_usable_items(items):
    record = delivered_record()
    record["items"] = items
    assert normalize_parcel(record)["contents"] is None
    del record["items"]
    assert normalize_parcel(record)["contents"] is None


def test_collected_order_line_is_a_delivered_pickup():
    raw = untracked_record()
    raw["order_status"] = "Prélevé le 20 novembre"  # amazon.fr, #58
    raw["delivered_on"] = "2026-11-20"
    parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["pickup"] is True
    raw["order_status"] = "Livré le 20 novembre"
    assert normalize_parcel(raw)["pickup"] is False


def test_a_parcel_delivered_to_a_pickup_point_waits_there(caplog):
    # #81: amazon.fr, "Livré au point de collecte Amazon", with no page state.
    raw = untracked_record()
    raw["order_status"] = "Livré : 29 novembre"
    raw["delivered_on"] = "2026-11-29"
    raw["events"] = [
        event("2026-11-29T10:17:00", "En cours de livraison"),
        event("2026-11-29T16:37:00", "Livré au point de collecte Amazon"),
    ]
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.AT_PICKUP_POINT
    assert parcel["pickup"] is True
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    assert caplog.text == ""


def test_a_parcel_collected_from_a_dhl_pickup_point(caplog):
    # #116: amazon.nl, short status PICKED_UP and no order-line date.
    raw = untracked_record()
    raw["page_state"] = {"shortStatus": "PICKED_UP"}
    raw["events"] = [
        event("2026-11-05T16:58:00", "Uit voor levering"),
        event("2026-11-05T19:22:00", "Beschikbaar voor ophalen"),
        event("2026-11-06T15:23:00", "Opgehaald door klant."),
    ]
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["pickup"] is True
    assert parcel["delivered_at"] == raw["events"][2]["timestamp"]
    assert caplog.text == ""


def test_a_collected_dutch_order_line_is_a_delivered_pickup():
    raw = untracked_record()
    raw["order_status"] = "Opgehaald op 6 november"  # amazon.nl, #116
    raw["delivered_on"] = "2026-11-06"
    parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["pickup"] is True


def test_a_collected_italian_order_line_is_a_delivered_pickup():
    raw = untracked_record()
    raw["page_state"] = {"shortStatus": "PICKED_UP"}
    raw["order_status"] = "Ritirato 25 settembre"  # amazon.it, a locker
    raw["delivered_on"] = "2026-09-25"
    parcel = normalize_parcel(raw)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["pickup"] is True
    assert parcel["delivered_at"].startswith("2026-09-25")


def test_the_italian_timeline_is_read(caplog):
    raw = untracked_record()
    raw["events"] = [
        event("2026-11-04T20:00:00", "Il pacco ha lasciato la struttura del mittente"),
        event(
            "2026-11-05T06:49:00",
            "Il pacco è arrivato presso la stazione di consegna finale",
        ),
        event("2026-11-05T10:41:00", "In consegna"),
        event("2026-11-05T12:30:00", "Consegnato"),
        event("2026-11-06T15:23:00", "Spedizione ritirata dall’Amazon Locker"),
    ]
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel(raw, include_history=True)
    assert [entry["status"] for entry in parcel["history"]] == [
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.OUT_FOR_DELIVERY,
        ParcelStatus.DELIVERED,
        ParcelStatus.DELIVERED,
    ]
    assert parcel["delivered_at"] == raw["events"][4]["timestamp"]
    assert caplog.text == ""


def test_the_sender_is_the_seller():
    assert (
        normalize_parcel({**active_record(), "seller": "EXAMPLE EU"})["sender"]
        == "EXAMPLE EU"
    )
    assert normalize_parcel(active_record())["sender"] is None
